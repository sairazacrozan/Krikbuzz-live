import assert from 'node:assert/strict'
import test from 'node:test'

import { createFanChatController } from './fanChatController.js'
import { createLiveMatchController } from './liveMatchController.js'
import { getChatMessages, sendChatMessage } from '../services/api.js'

function waitMs(ms) {
    return new Promise(resolve => setTimeout(resolve, ms))
}

function makeChatMsg(id, text = `Message ${id}`, overrides = {}) {
    return {
        id,
        match_id: 'demo',
        user_id: 2,
        display_name: 'CricketKing',
        text,
        created_at: '2026-12-25T13:30:00Z',
        ...overrides
    }
}

test('chat API functions build cursor pagination URLs, auth headers, and capture Retry-After on 429', async () => {
    const calls = []
    const originalFetch = globalThis.fetch
    globalThis.fetch = async (url, init) => {
        calls.push({ url, init })
        if (calls.length === 3) {
            return {
                ok: false,
                status: 429,
                headers: new Headers({ 'Retry-After': '7' }),
                text: async () => JSON.stringify({ detail: 'Rate limit exceeded' })
            }
        }
        return {
            ok: true,
            status: 200,
            headers: new Headers(),
            text: async () => JSON.stringify({ messages: [] })
        }
    }

    try {
        await getChatMessages('demo', { limit: 50, beforeId: 100 })
        await getChatMessages('demo', { limit: 25, afterId: 40 })
        await assert.rejects(
            () => sendChatMessage('demo', 'Go team!', 'jwt-chat'),
            err => err.status === 429 && err.retryAfter === 7
        )

        assert.match(calls[0].url, /\/api\/matches\/demo\/chat\?limit=50&before_id=100$/)
        assert.match(calls[1].url, /\/api\/matches\/demo\/chat\?limit=25&after_id=40$/)
        assert.equal(calls[2].init.method, 'POST')
        assert.equal(calls[2].init.headers.Authorization, 'Bearer jwt-chat')
        assert.deepEqual(JSON.parse(calls[2].init.body), { text: 'Go team!' })
    } finally {
        globalThis.fetch = originalFetch
    }
})

test('fanChatController deduplicates REST + WS + POST, resolves handoff gaps, loads older, and recovers after reconnect', async () => {
    let state = null
    let historyCall = 0
    const afterIdsRequested = []
    const beforeIdsRequested = []
    let resolveInitialHistory

    const controller = createFanChatController({
        matchId: 'demo',
        token: 'tok-fan',
        api: {
            getChatMessages: async (_id, opts) => {
                if (opts?.beforeId != null) {
                    beforeIdsRequested.push(opts.beforeId)
                    return {
                        match_id: 'demo',
                        messages: [makeChatMsg(1), makeChatMsg(2)],
                        has_more_older: false
                    }
                }
                if (opts?.afterId != null) {
                    afterIdsRequested.push(opts.afterId)
                    // Authoritatively recovers missed message 11 when WS jumped ahead to 12
                    return {
                        match_id: 'demo',
                        messages: [makeChatMsg(11, 'Concurrent commit'), makeChatMsg(12)],
                        has_more_older: false
                    }
                }
                historyCall += 1
                if (historyCall === 1) {
                    return new Promise(resolve => {
                        resolveInitialHistory = resolve
                    })
                }
                return { match_id: 'demo', messages: [], has_more_older: false }
            },
            sendChatMessage: async (_id, text) => makeChatMsg(12, text, { user_id: 9 })
        },
        onStateChange: s => {
            state = s
        }
    })

    controller.start()
    // Simulate WS message id=12 arriving WHILE initial history (expecting up to id=10) is in flight!
    controller.receiveWebSocketMessage(makeChatMsg(12))

    resolveInitialHistory({
        match_id: 'demo',
        messages: [makeChatMsg(9), makeChatMsg(10)],
        has_more_older: true
    })
    await waitMs(25)

    // Handoff gap (10 -> 12) triggered authoritative afterId=10 recovery, recovering id=11 with zero duplicates!
    assert.deepEqual(afterIdsRequested, [10])
    assert.deepEqual(state.messages.map(m => m.id), [9, 10, 11, 12])
    assert.equal(controller.getRecoveredCursorId(), 12)

    // Load older messages via before_id=9
    await controller.loadOlderMessages()
    assert.deepEqual(beforeIdsRequested, [9])
    assert.deepEqual(state.messages.map(m => m.id), [1, 2, 9, 10, 11, 12])
    assert.equal(state.hasMoreOlder, false)

    // Sending message already delivered via WS deduplicates cleanly
    const sentOk = await controller.sendMessage('Message 12')
    assert.equal(sentOk, true)
    assert.deepEqual(state.messages.map(m => m.id), [1, 2, 9, 10, 11, 12])

    // Reconnect increments replaySyncCount -> triggers after_id=12 catch-up
    controller.observeReplaySync(1)
    await waitMs(20)
    assert.deepEqual(afterIdsRequested, [10, 12])

    controller.dispose()
})

test('fanChatController handles 422 moderation rejection, 429 countdown, 503 outage, 401 expiry, and disposes timers', async () => {
    let state = null
    let mode = '422'
    const controller = createFanChatController({
        matchId: 'demo',
        token: 'tok-fan',
        api: {
            getChatMessages: async () => ({ match_id: 'demo', messages: [], has_more_older: false }),
            sendChatMessage: async () => {
                if (mode === '422') {
                    const err = new Error('Message rejected by moderation: Abusive language')
                    err.status = 422
                    throw err
                }
                if (mode === '429') {
                    const err = new Error('Rate limit exceeded')
                    err.status = 429
                    err.retryAfter = 2
                    throw err
                }
                if (mode === '503') {
                    const err = new Error('AI moderation service unavailable')
                    err.status = 503
                    throw err
                }
                const err = new Error('Unauthorized')
                err.status = 401
                throw err
            }
        },
        onStateChange: s => {
            state = s
        }
    })

    controller.start()
    await waitMs(15)

    assert.equal(await controller.sendMessage('bad words'), false)
    assert.match(state.moderationReason, /Abusive language/)

    mode = '503'
    assert.equal(await controller.sendMessage('hello'), false)
    assert.equal(state.aiUnavailable, true)

    mode = '429'
    assert.equal(await controller.sendMessage('fast spam'), false)
    assert.equal(state.rateLimitSeconds, 2)
    await waitMs(1150)
    assert.equal(state.rateLimitSeconds, 1)
    await waitMs(1150)
    assert.equal(state.rateLimitSeconds, 0)

    mode = '401'
    assert.equal(await controller.sendMessage('expired'), false)
    assert.equal(state.authExpired, true)

    controller.dispose()
})

test('liveMatchController routes chat_message to subscribers without touching ball seq or leaderboard state', async () => {
    class MockWs {
        constructor(url) {
            this.url = url
        }
        close() {}
    }
    const sockets = []
    let matchState = null
    const receivedChats = []

    const controller = createLiveMatchController({
        matchId: 'demo',
        api: {
            getMatches: async () => [{ id: 'demo', match_cycle_id: 1, latest_seq: 1, status: 'live' }],
            getMatchBalls: async () => ({
                balls: [{ match_id: 'demo', seq: 1, innings: 1, score_runs: 1, score_wickets: 0, score_legal_balls: 1 }]
            }),
            simulateDelivery: async () => ({})
        },
        createWebSocket: url => {
            const ws = new MockWs(url)
            sockets.push(ws)
            return ws
        },
        onStateChange: s => {
            matchState = s
        }
    })

    const unsub = controller.subscribeChatMessages(msg => receivedChats.push(msg))
    controller.start()
    await waitMs(20)
    sockets[0].onopen()

    sockets[0].onmessage({
        data: JSON.stringify({
            type: 'chat_message',
            match_id: 'demo',
            message: makeChatMsg(7, 'Nice cover drive!')
        })
    })
    // Wrong match_id ignored cleanly
    sockets[0].onmessage({
        data: JSON.stringify({
            type: 'chat_message',
            match_id: 'other_match',
            message: makeChatMsg(8, 'Wrong room', { match_id: 'other_match' })
        })
    })

    assert.equal(receivedChats.length, 1)
    assert.equal(receivedChats[0].id, 7)
    assert.equal(matchState.balls.length, 1)
    assert.equal(controller.getContiguousSeq(), 1)
    assert.equal(matchState.leaderboardInvalidation, null)

    unsub()
    controller.dispose()
})
