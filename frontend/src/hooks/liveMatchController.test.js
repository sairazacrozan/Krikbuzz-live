import assert from 'node:assert/strict'
import test from 'node:test'

import { createLiveMatchController } from './liveMatchController.js'

function makeMatch(overrides = {}) {
    return {
        id: 'demo',
        team_a_name: 'Krikbuzz Strikers',
        team_a_short: 'KST',
        team_b_name: 'Coastal Royals',
        team_b_short: 'CRY',
        status: 'live',
        match_cycle_id: 1,
        current_innings: 1,
        batting_team: 'KST',
        bowling_team: 'CRY',
        runs: 10,
        wickets: 0,
        legal_balls: 4,
        overs: '0.4',
        current_run_rate: 15.0,
        required_run_rate: null,
        first_innings_total: null,
        target_score: null,
        striker_name: 'Aarav Sharma',
        non_striker_name: 'Rohan Verma',
        current_bowler_name: 'Vikramaditya Sen',
        is_free_hit: false,
        latest_seq: 4,
        result: null,
        updated_at: '2026-12-24T08:00:00Z',
        ...overrides
    }
}

function makeBall(seq, overrides = {}) {
    return {
        match_id: 'demo',
        seq,
        match_cycle_id: 1,
        innings: 1,
        over_number: Math.floor((seq - 1) / 6),
        ball_in_over: ((seq - 1) % 6) + 1,
        delivery_notation: `${Math.floor((seq - 1) / 6)}.${((seq - 1) % 6) + 1}`,
        batter: 'Aarav Sharma',
        bowler: 'Vikramaditya Sen',
        runs_off_bat: 1,
        extra_runs: 0,
        extra_type: null,
        total_runs: 1,
        is_wicket: false,
        wicket_type: null,
        dismissed_player: null,
        is_legal_delivery: true,
        score_runs: 10 + seq,
        score_wickets: 0,
        score_legal_balls: seq,
        score_overs: `${Math.floor(seq / 6)}.${seq % 6}`,
        commentary: null,
        created_at: '2026-12-24T08:00:02Z',
        ...overrides
    }
}

class MockWebSocket {
    constructor(url) {
        this.url = url
        this.closed = false
        this.onopen = null
        this.onmessage = null
        this.onerror = null
        this.onclose = null
    }

    open() {
        this.onopen?.()
    }

    receive(payload) {
        const data = typeof payload === 'string' ? payload : JSON.stringify(payload)
        this.onmessage?.({ data })
    }

    close() {
        this.closed = true
    }

    triggerClose() {
        this.closed = true
        this.onclose?.()
    }
}

function flushMicrotasks() {
    return new Promise(resolve => setTimeout(resolve, 15))
}

test('initial REST-to-WebSocket handoff, heartbeat, malformed event, and duplicate prevention', async () => {
    const sockets = []
    let latestState = null
    const replayCalls = []

    const controller = createLiveMatchController({
        matchId: 'demo',
        env: { VITE_API_URL: 'http://127.0.0.1:8000' },
        api: {
            getMatches: async () => [makeMatch({ latest_seq: 4 })],
            getMatchBalls: async (id, since) => {
                replayCalls.push({ id, since })
                return { balls: [makeBall(1), makeBall(2), makeBall(3), makeBall(4)] }
            },
            simulateDelivery: async () => {
                throw new Error('not called')
            }
        },
        createWebSocket: url => {
            const ws = new MockWebSocket(url)
            sockets.push(ws)
            return ws
        },
        onStateChange: s => {
            latestState = s
        }
    })

    controller.start()
    await flushMicrotasks()

    assert.equal(replayCalls.length, 1)
    assert.equal(replayCalls[0].since, 0)
    assert.equal(sockets.length, 1)
    assert.equal(sockets[0].url, 'ws://127.0.0.1:8000/ws?matchId=demo&since=4')

    sockets[0].open()
    assert.equal(latestState.connectionState, 'live')

    // Heartbeat does not add to balls
    sockets[0].receive({ type: 'heartbeat' })
    assert.equal(latestState.balls.length, 4)

    // leaderboard_update does not add to balls, advance seq, trigger gap recovery, or alter match
    sockets[0].receive({
        type: 'leaderboard_update',
        match_id: 'demo',
        match_cycle_id: 1,
        innings: 1,
        over_number: 0,
        delivery_seq: 42,
        predictions_scored: 12,
        predictions_voided: 0,
        reason: 'over_scored'
    })
    assert.equal(latestState.balls.length, 4)
    assert.equal(controller.getContiguousSeq(), 4)
    assert.equal(replayCalls.length, 1)

    // Malformed JSON and invalid ball ignored cleanly
    sockets[0].receive('{not valid json')
    sockets[0].receive({ type: 'ball', seq: 'bad' })
    assert.equal(latestState.balls.length, 4)

    // Valid ball seq=5 + duplicate seq=5
    const match5 = makeMatch({ latest_seq: 5, runs: 15, legal_balls: 5 })
    sockets[0].receive({ type: 'ball', ...makeBall(5), match: match5 })
    sockets[0].receive({ type: 'ball', ...makeBall(5), match: match5 })
    assert.equal(latestState.balls.length, 5)
    assert.equal(controller.getContiguousSeq(), 5)
    assert.equal(latestState.match.runs, 15)

    // Backend sync_required (e.g. Redis reconnect recovery) increments replaySyncCount
    const prevReplaySyncCount = latestState.replaySyncCount
    sockets[0].receive({ type: 'sync_required', match_id: 'demo', reason: 'redis_reconnect' })
    assert.equal(latestState.replaySyncCount, prevReplaySyncCount + 1)

    controller.dispose()
})

test('missing sequence recovery, replay without match snapshot, and stale REST protection', async () => {
    const sockets = []
    let latestState = null
    let matchFetchCount = 0
    const gapCalls = []

    const controller = createLiveMatchController({
        matchId: 'demo',
        env: { VITE_API_URL: 'https://api.krikbuzz.live' },
        api: {
            getMatches: async () => {
                matchFetchCount += 1
                if (matchFetchCount === 1) {
                    return [makeMatch({ latest_seq: 2 })]
                }
                // Stale response with latest_seq=3 while WS already delivered seq=5
                return [makeMatch({ latest_seq: 3, runs: 12 })]
            },
            getMatchBalls: async (_id, since) => {
                gapCalls.push(since)
                if (since === 0) {
                    return { balls: [makeBall(1), makeBall(2)] }
                }
                // Gap recovery for since=2 returns missing balls 3, 4, 5
                return { balls: [makeBall(3), makeBall(4), makeBall(5)] }
            },
            simulateDelivery: async () => {
                throw new Error('not called')
            }
        },
        createWebSocket: url => {
            const ws = new MockWebSocket(url)
            sockets.push(ws)
            return ws
        },
        onStateChange: s => {
            latestState = s
        }
    })

    controller.start()
    await flushMicrotasks()
    sockets[0].open()

    // Live event with match at seq=5 arrives while seq=3,4 are missing -> cursor must NOT jump to 5 yet!
    const wsMatch5 = makeMatch({ latest_seq: 5, runs: 30, legal_balls: 5 })
    sockets[0].receive({ type: 'ball', ...makeBall(5), match: wsMatch5 })
    await flushMicrotasks()

    // Gap recovery fetched since=2, merged 3,4,5, advanced contiguousSeq to 5, and ignored stale REST match (seq=3)
    assert.deepEqual(gapCalls, [0, 2])
    assert.deepEqual(latestState.balls.map(b => b.seq), [1, 2, 3, 4, 5])
    assert.equal(controller.getContiguousSeq(), 5)
    assert.equal(latestState.match.latest_seq, 5)
    assert.equal(latestState.match.runs, 30)

    // Replay event without match object triggers snapshot refresh
    matchFetchCount = 1
    let refreshedTo6 = false
    const controller2 = createLiveMatchController({
        matchId: 'demo',
        env: { VITE_API_URL: 'http://127.0.0.1:8000' },
        api: {
            getMatches: async () => {
                if (!refreshedTo6) {
                    refreshedTo6 = true
                    return [makeMatch({ latest_seq: 5, runs: 30 })]
                }
                return [makeMatch({ latest_seq: 6, runs: 34, striker_name: 'Rohan Verma' })]
            },
            getMatchBalls: async () => ({ balls: [makeBall(5)] }),
            simulateDelivery: async () => {
                throw new Error('not called')
            }
        },
        createWebSocket: url => {
            const ws = new MockWebSocket(url)
            sockets.push(ws)
            return ws
        },
        onStateChange: s => {
            latestState = s
        }
    })
    controller2.start()
    await flushMicrotasks()
    sockets[1].open()
    sockets[1].receive({ type: 'ball', ...makeBall(6) }) // no match object!
    await new Promise(resolve => setTimeout(resolve, 160))

    assert.equal(latestState.match.latest_seq, 6)
    assert.equal(latestState.match.runs, 34)
    assert.equal(latestState.match.striker_name, 'Rohan Verma')

    controller.dispose()
    controller2.dispose()
})

test('reconnection uses last contiguous seq and deduplicates admin REST + WS events', async () => {
    const sockets = []
    let latestState = null

    const controller = createLiveMatchController({
        matchId: 'demo',
        env: { VITE_API_URL: 'http://127.0.0.1:8000' },
        randomFn: () => 0.5,
        api: {
            getMatches: async () => [makeMatch({ latest_seq: 2 })],
            getMatchBalls: async () => ({ balls: [makeBall(1), makeBall(2)] }),
            simulateDelivery: async () => ({
                event: 'delivery',
                started_new_cycle: false,
                ball: makeBall(3, { runs_off_bat: 6, total_runs: 6 }),
                match: makeMatch({ latest_seq: 3, runs: 16 })
            })
        },
        createWebSocket: url => {
            const ws = new MockWebSocket(url)
            sockets.push(ws)
            return ws
        },
        onStateChange: s => {
            latestState = s
        }
    })

    controller.start()
    await flushMicrotasks()
    sockets[0].open()

    // Admin simulates seq=3 via REST, then WebSocket also delivers seq=3 -> appears once
    await controller.triggerSimulate('admin-jwt')
    sockets[0].receive({
        type: 'ball',
        ...makeBall(3, { runs_off_bat: 6, total_runs: 6 }),
        match: makeMatch({ latest_seq: 3, runs: 16 })
    })
    assert.deepEqual(latestState.balls.map(b => b.seq), [1, 2, 3])

    // Socket closes -> reconnects after ~1000ms using since=3
    sockets[0].triggerClose()
    assert.equal(latestState.connectionState, 'reconnecting')
    await new Promise(resolve => setTimeout(resolve, 1080))

    assert.equal(sockets.length, 2)
    assert.equal(sockets[1].url, 'ws://127.0.0.1:8000/ws?matchId=demo&since=3')
    sockets[1].open()
    assert.equal(latestState.connectionState, 'live')

    controller.dispose()
})

test('React StrictMode mount-unmount-remount leaves only one active WebSocket', async () => {
    const sockets = []
    let resolveMatches
    const controller1 = createLiveMatchController({
        matchId: 'demo',
        env: { VITE_API_URL: 'http://127.0.0.1:8000' },
        api: {
            getMatches: () => new Promise(res => { resolveMatches = res }),
            getMatchBalls: async () => ({ balls: [] }),
            simulateDelivery: async () => ({})
        },
        createWebSocket: url => {
            const ws = new MockWebSocket(url)
            sockets.push(ws)
            return ws
        },
        onStateChange: () => {}
    })

    // First StrictMode mount starts, then unmounts before initial REST resolves
    controller1.start()
    controller1.dispose()
    resolveMatches([makeMatch({ latest_seq: 0 })])
    await flushMicrotasks()
    assert.equal(sockets.length, 0)

    // Second StrictMode mount creates exactly 1 WebSocket
    const controller2 = createLiveMatchController({
        matchId: 'demo',
        env: { VITE_API_URL: 'http://127.0.0.1:8000' },
        api: {
            getMatches: async () => [makeMatch({ latest_seq: 0 })],
            getMatchBalls: async () => ({ balls: [] }),
            simulateDelivery: async () => ({})
        },
        createWebSocket: url => {
            const ws = new MockWebSocket(url)
            sockets.push(ws)
            return ws
        },
        onStateChange: () => {}
    })
    controller2.start()
    await flushMicrotasks()
    assert.equal(sockets.length, 1)

    controller2.dispose()
    assert.equal(sockets[0].closed, true)
})
