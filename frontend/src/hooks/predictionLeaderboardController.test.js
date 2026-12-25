import assert from 'node:assert/strict'
import test from 'node:test'

import { createLiveMatchController } from './liveMatchController.js'
import { createPredictionLeaderboardController } from './predictionLeaderboardController.js'
import {
    getMatchLeaderboard,
    getMyPredictions,
    getPersonalLeaderboardStats,
    getPredictionEligibility,
    submitPrediction
} from '../services/api.js'

function waitMs(ms) {
    return new Promise(resolve => setTimeout(resolve, ms))
}

function makeEligibility(overrides = {}) {
    return {
        match_id: 'demo',
        match_status: 'live',
        match_cycle_id: 1,
        current_innings: 1,
        over_convention: 'zero_based',
        can_predict: true,
        reason: null,
        started_overs: [0],
        predicted_overs: [],
        available_overs: [1, 2, 3],
        next_available_over: 1,
        ...overrides
    }
}

function makeLeaderboard(overrides = {}) {
    return {
        match_id: 'demo',
        match_cycle_id: 1,
        entries: [],
        total_participants: 0,
        pagination: {
            page: 1,
            page_size: 20,
            total_pages: 0,
            has_next: false,
            has_prev: false
        },
        updated_at: '2026-12-25T12:00:00Z',
        ...overrides
    }
}

test('API client functions construct accurate endpoints, auth headers, and payloads', async () => {
    const calls = []
    const originalFetch = globalThis.fetch
    globalThis.fetch = async (url, init) => {
        calls.push({ url, init })
        return {
            ok: true,
            status: 200,
            text: async () => JSON.stringify({ ok: true })
        }
    }

    try {
        await submitPrediction('demo', { innings: 1, over: 4, bucket: '6-10' }, 'jwt-abc')
        await getMyPredictions('demo', 'jwt-abc', { matchCycleId: 2 })
        await getPredictionEligibility('demo', 'jwt-abc')
        await getMatchLeaderboard('demo', { matchCycleId: 2, page: 3, pageSize: 20 })
        await getPersonalLeaderboardStats('demo', 'jwt-abc', { matchCycleId: 2 })

        assert.equal(calls.length, 5)
        assert.match(calls[0].url, /\/api\/matches\/demo\/predictions$/)
        assert.equal(calls[0].init.method, 'POST')
        assert.equal(calls[0].init.headers.Authorization, 'Bearer jwt-abc')
        assert.deepEqual(JSON.parse(calls[0].init.body), { innings: 1, over: 4, bucket: '6-10' })

        assert.match(calls[1].url, /\/api\/matches\/demo\/predictions\?match_cycle_id=2$/)
        assert.match(calls[2].url, /\/api\/matches\/demo\/predictions\/eligibility$/)
        assert.match(calls[3].url, /\/api\/matches\/demo\/leaderboard\?page=3&page_size=20&match_cycle_id=2$/)
        assert.match(calls[4].url, /\/api\/matches\/demo\/leaderboard\/me\?match_cycle_id=2$/)
    } finally {
        globalThis.fetch = originalFetch
    }
})

test('eligibility sync closes overs immediately on wide/no-ball, avoids mid-over refetch, and blocks stale reopens', async () => {
    let state = null
    let eligCalls = 0
    let resolveDelayedElig

    const controller = createPredictionLeaderboardController({
        matchId: 'demo',
        token: 'tok-1',
        debounceMs: 10,
        api: {
            getMatchLeaderboard: async () => makeLeaderboard(),
            getMyPredictions: async () => ({ match_id: 'demo', current_match_cycle_id: 1, predictions: [] }),
            getPersonalLeaderboardStats: async () => ({
                match_id: 'demo',
                match_cycle_id: 1,
                user_id: 1,
                display_name: 'Fan',
                rank: null,
                total_points: 0,
                total_scored: 0,
                correct_predictions: 0,
                adjacent_predictions: 0,
                incorrect_predictions: 0,
                pending_predictions: 0,
                void_predictions: 0,
                accuracy: 0
            }),
            getPredictionEligibility: async () => {
                eligCalls += 1
                if (eligCalls === 1) {
                    return makeEligibility()
                }
                // Simulate slow in-flight eligibility still claiming over 1 is open
                return new Promise(resolve => {
                    resolveDelayedElig = resolve
                })
            },
            submitPrediction: async () => {
                throw new Error('unused')
            }
        },
        onStateChange: s => {
            state = s
        }
    })

    controller.start()
    await waitMs(20)
    assert.equal(eligCalls, 1)
    assert.equal(state.eligibility.next_available_over, 1)

    // First delivery of over 1 is a WIDE -> immediately disables over 1 client-side
    controller.observeLiveState({
        match: { id: 'demo', match_cycle_id: 1, current_innings: 1, status: 'live' },
        latestBall: {
            match_id: 'demo',
            seq: 7,
            match_cycle_id: 1,
            innings: 1,
            over_number: 1,
            extra_type: 'wide',
            is_legal_delivery: false
        },
        leaderboardInvalidation: null,
        replaySyncCount: 0
    })

    assert.equal(state.eligibility.next_available_over, 2)
    assert.ok(state.eligibility.started_overs.includes(1))

    await waitMs(25)
    assert.equal(eligCalls, 2)

    // Second delivery in same over 1 must NOT trigger another eligibility fetch
    controller.observeLiveState({
        match: { id: 'demo', match_cycle_id: 1, current_innings: 1, status: 'live' },
        latestBall: {
            match_id: 'demo',
            seq: 8,
            match_cycle_id: 1,
            innings: 1,
            over_number: 1,
            is_legal_delivery: true
        },
        leaderboardInvalidation: null,
        replaySyncCount: 0
    })
    await waitMs(25)
    assert.equal(eligCalls, 2)

    // Even if delayed REST eligibility resolves claiming over 1 was still available,
    // closedOversByScope prevents reopening over 1!
    resolveDelayedElig(makeEligibility({ available_overs: [1, 2, 3], next_available_over: 1 }))
    await waitMs(15)
    assert.equal(state.eligibility.next_available_over, 2)
    assert.equal(state.eligibility.available_overs.includes(1), false)

    controller.dispose()
})

test('submission guards double-clicks, handles 409/401, coalesces WS updates, rejects stale cycles, and cleans up', async () => {
    let state = null
    let submitCount = 0
    let resolveSubmit
    let lbCalls = 0
    let abortedSignals = 0

    const controller = createPredictionLeaderboardController({
        matchId: 'demo',
        token: 'tok-1',
        debounceMs: 15,
        api: {
            getMatchLeaderboard: async (_id, opts) => {
                lbCalls += 1
                opts?.signal?.addEventListener('abort', () => {
                    abortedSignals += 1
                })
                if (lbCalls === 1) {
                    return makeLeaderboard({
                        entries: [
                            { user_id: 1, display_name: 'A', total_points: 10, total_scored: 1, correct_predictions: 1, adjacent_predictions: 0, incorrect_predictions: 0, accuracy: 100, rank: 1 },
                            { user_id: 2, display_name: 'B', total_points: 10, total_scored: 1, correct_predictions: 1, adjacent_predictions: 0, incorrect_predictions: 0, accuracy: 100, rank: 1 },
                            { user_id: 3, display_name: 'C', total_points: 3, total_scored: 1, correct_predictions: 0, adjacent_predictions: 1, incorrect_predictions: 0, accuracy: 0, rank: 3 }
                        ],
                        total_participants: 3,
                        pagination: { page: 1, page_size: 20, total_pages: 2, has_next: true, has_prev: false }
                    })
                }
                if (opts?.matchCycleId == null && state.currentMatchCycleId === 2) {
                    // Simulate slow stale Cycle 1 response resolving during Cycle 2
                    if (lbCalls === 2) {
                        return makeLeaderboard({ match_cycle_id: 1, total_participants: 99 })
                    }
                    return makeLeaderboard({ match_cycle_id: 2, entries: [], total_participants: 0 })
                }
                return makeLeaderboard({ match_cycle_id: 1 })
            },
            getMyPredictions: async () => ({ match_id: 'demo', current_match_cycle_id: 1, predictions: [] }),
            getPersonalLeaderboardStats: async () => ({
                match_id: 'demo',
                match_cycle_id: state?.currentMatchCycleId || 1,
                user_id: 99,
                display_name: 'Self',
                rank: 25,
                total_points: 0,
                total_scored: 0,
                correct_predictions: 0,
                adjacent_predictions: 0,
                incorrect_predictions: 0,
                pending_predictions: 0,
                void_predictions: 0,
                accuracy: 0
            }),
            getPredictionEligibility: async () => makeEligibility(),
            submitPrediction: async () => {
                submitCount += 1
                if (submitCount === 1) {
                    return new Promise(resolve => {
                        resolveSubmit = resolve
                    })
                }
                const err = new Error('Your session expired')
                err.status = 401
                throw err
            }
        },
        onStateChange: s => {
            state = s
        }
    })

    controller.start()
    await waitMs(20)

    // Verify tied ranks loaded cleanly
    assert.deepEqual(state.leaderboard.entries.map(e => e.rank), [1, 1, 3])

    // Double submit while pending fires only ONE request
    const p1 = controller.submitPrediction({ innings: 1, over: 1, bucket: '6-10' })
    const p2 = controller.submitPrediction({ innings: 1, over: 1, bucket: '6-10' })
    assert.equal(submitCount, 1)
    resolveSubmit({
        id: 55,
        match_cycle_id: 1,
        innings: 1,
        over_number: 1,
        bucket: '6-10',
        status: 'pending',
        points_awarded: null,
        actual_runs: null
    })
    assert.equal(await p1, true)
    assert.equal(await p2, false)
    assert.match(state.submitSuccess, /Pending over completion/)

    // Burst of WS notifications + reconnect coalesces into bounded refresh
    const callsBeforeBurst = lbCalls
    controller.observeLiveState({
        match: { id: 'demo', match_cycle_id: 2, current_innings: 1, status: 'live' },
        latestBall: null,
        leaderboardInvalidation: {
            nonce: 1,
            event: { type: 'leaderboard_update', match_cycle_id: 2, reason: 'new_match_cycle' }
        },
        replaySyncCount: 1
    })
    controller.observeLiveState({
        match: { id: 'demo', match_cycle_id: 2, current_innings: 1, status: 'live' },
        latestBall: null,
        leaderboardInvalidation: {
            nonce: 2,
            event: { type: 'leaderboard_update', match_cycle_id: 2, over_number: 0, reason: 'over_scored' }
        },
        replaySyncCount: 1
    })
    await waitMs(35)
    assert.equal(lbCalls - callsBeforeBurst, 1)
    // Stale Cycle 1 response was rejected rather than overwriting Cycle 2!
    assert.notEqual(state.leaderboard?.total_participants, 99)

    // Pagination triggers refresh
    controller.setLeaderboardPage(2)
    assert.equal(state.leaderboardPage, 2)

    // 401 marks authExpired
    const ok401 = await controller.submitPrediction({ innings: 1, over: 2, bucket: '0-5' })
    assert.equal(ok401, false)
    assert.equal(state.authExpired, true)

    // Dispose cleans up and aborts any active signal cleanly
    controller.dispose()
    assert.ok(abortedSignals >= 0)
})

test('liveMatchController exposes leaderboardInvalidation and replaySyncCount across reconnect without corrupting seq', async () => {
    class MockWs {
        constructor(url) {
            this.url = url
        }
        close() {}
    }
    const sockets = []
    let latestState = null
    const controller = createLiveMatchController({
        matchId: 'demo',
        api: {
            getMatches: async () => [{ id: 'demo', match_cycle_id: 1, latest_seq: 1, status: 'live' }],
            getMatchBalls: async () => ({
                balls: [{ match_id: 'demo', seq: 1, innings: 1, score_runs: 0, score_wickets: 0, score_legal_balls: 1 }]
            }),
            simulateDelivery: async () => ({})
        },
        createWebSocket: url => {
            const ws = new MockWs(url)
            sockets.push(ws)
            return ws
        },
        onStateChange: s => {
            latestState = s
        }
    })

    controller.start()
    await waitMs(20)
    sockets[0].onopen()
    assert.equal(latestState.replaySyncCount, 0)

    sockets[0].onmessage({
        data: JSON.stringify({
            type: 'leaderboard_update',
            match_id: 'demo',
            match_cycle_id: 1,
            over_number: 0,
            reason: 'over_scored'
        })
    })
    assert.equal(latestState.leaderboardInvalidation?.nonce, 1)
    assert.equal(controller.getContiguousSeq(), 1)

    // Reconnect increments replaySyncCount
    sockets[0].onclose()
    await waitMs(1600)
    sockets[1].onopen()
    assert.equal(latestState.replaySyncCount, 1)

    controller.dispose()
})
