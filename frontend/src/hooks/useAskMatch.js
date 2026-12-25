import { useCallback, useEffect, useRef, useState } from 'react'

import { askMatchQuestion, getMatchSummary } from '../services/api'

export function useAskMatch({ matchId = 'demo', token = null, latestSummary = null }) {
    const [qaHistory, setQaHistory] = useState([])
    const [asking, setAsking] = useState(false)
    const [askError, setAskError] = useState('')
    const [authExpired, setAuthExpired] = useState(false)

    const [summary, setSummary] = useState(null)
    const [summaryLoading, setSummaryLoading] = useState(true)
    const [summaryError, setSummaryError] = useState('')

    const askAbortRef = useRef(null)
    const summaryAbortRef = useRef(null)
    const askingRef = useRef(false)

    const refreshSummary = useCallback(async () => {
        if (summaryAbortRef.current) {
            summaryAbortRef.current.abort()
        }
        const controller = new AbortController()
        summaryAbortRef.current = controller
        setSummaryLoading(true)
        setSummaryError('')

        try {
            const data = await getMatchSummary(matchId, { signal: controller.signal })
            setSummary(data)
        } catch (error) {
            if (error?.name !== 'AbortError') {
                setSummaryError(error?.message || 'Unable to load match summary.')
            }
        } finally {
            if (summaryAbortRef.current === controller) {
                summaryAbortRef.current = null
            }
            setSummaryLoading(false)
        }
    }, [matchId])

    useEffect(() => {
        let active = true
        const controller = new AbortController()
        summaryAbortRef.current = controller

        getMatchSummary(matchId, { signal: controller.signal })
            .then(data => {
                if (active) {
                    setSummary(data)
                    setSummaryError('')
                }
            })
            .catch(error => {
                if (active && error?.name !== 'AbortError') {
                    setSummaryError(error?.message || 'Unable to load match summary.')
                }
            })
            .finally(() => {
                if (active) {
                    setSummaryLoading(false)
                }
            })

        return () => {
            active = false
            controller.abort()
            askAbortRef.current?.abort()
        }
    }, [matchId])

    const effectiveSummary =
        latestSummary && latestSummary.match_id === matchId
            ? {
                  ...(summary || {}),
                  match_id: latestSummary.match_id,
                  match_cycle_id: latestSummary.match_cycle_id,
                  innings: latestSummary.innings,
                  summary: latestSummary.summary,
                  source: latestSummary.source
              }
            : summary

    const submitQuestion = useCallback(
        async rawQuestion => {
            if (askingRef.current) {
                return false
            }

            if (!token) {
                setAuthExpired(true)
                setAskError('Your session has expired. Please sign in again.')
                return false
            }

            const trimmed = String(rawQuestion || '').trim()
            if (trimmed.length < 3 || trimmed.length > 300) {
                setAskError('Ask a question between 3 and 300 characters.')
                return false
            }

            if (askAbortRef.current) {
                askAbortRef.current.abort()
            }
            const controller = new AbortController()
            askAbortRef.current = controller

            askingRef.current = true
            setAsking(true)
            setAskError('')

            try {
                const res = await askMatchQuestion(matchId, trimmed, token, {
                    signal: controller.signal
                })
                setQaHistory(prev => [res, ...prev].slice(0, 12))
                return true
            } catch (error) {
                if (error?.name === 'AbortError') {
                    return false
                }
                if (error?.status === 401) {
                    setAuthExpired(true)
                    setAskError('Your session has expired. Please sign in again.')
                } else {
                    setAskError(
                        error?.message || 'Ask the Match is temporarily unavailable. Please try again.'
                    )
                }
                return false
            } finally {
                if (askAbortRef.current === controller) {
                    askAbortRef.current = null
                }
                askingRef.current = false
                setAsking(false)
            }
        },
        [matchId, token]
    )

    const clearAskError = useCallback(() => {
        setAskError('')
    }, [])

    return {
        qaHistory,
        asking,
        askError,
        authExpired,
        summary: effectiveSummary,
        summaryLoading,
        summaryError,
        submitQuestion,
        refreshSummary,
        clearAskError
    }
}
