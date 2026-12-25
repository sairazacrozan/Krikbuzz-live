import { useCallback, useEffect, useRef, useState } from 'react'

import { createPredictionLeaderboardController } from './predictionLeaderboardController'

const INITIAL_STATE = {
    eligibility: null,
    eligibilityLoading: true,
    eligibilityError: '',
    predictions: [],
    predictionsCycleId: null,
    currentMatchCycleId: null,
    predictionsLoading: true,
    predictionsError: '',
    personalStats: null,
    statsLoading: true,
    statsError: '',
    leaderboard: null,
    leaderboardLoading: true,
    leaderboardError: '',
    selectedLeaderboardCycleId: null,
    selectedPredictionsCycleId: null,
    leaderboardPage: 1,
    leaderboardPageSize: 20,
    submitting: false,
    submitError: '',
    submitSuccess: '',
    authExpired: false,
    lastAnnouncement: ''
}

export function usePredictionLeaderboard({
    matchId = 'demo',
    token = null,
    match,
    latestBall,
    leaderboardInvalidation,
    replaySyncCount
}) {
    const [state, setState] = useState(INITIAL_STATE)
    const controllerRef = useRef(null)
    const latestTokenRef = useRef(token)

    useEffect(() => {
        const controller = createPredictionLeaderboardController({
            matchId,
            token: latestTokenRef.current,
            onStateChange: setState
        })
        controllerRef.current = controller
        controller.start()

        return () => {
            controller.dispose()
            if (controllerRef.current === controller) {
                controllerRef.current = null
            }
        }
    }, [matchId])

    useEffect(() => {
        latestTokenRef.current = token
        controllerRef.current?.setToken(token)
    }, [token])

    useEffect(() => {
        controllerRef.current?.observeLiveState({
            match,
            latestBall,
            leaderboardInvalidation,
            replaySyncCount
        })
    }, [match, latestBall, leaderboardInvalidation, replaySyncCount])

    const submitPrediction = useCallback(payload => {
        return controllerRef.current?.submitPrediction(payload)
    }, [])

    const setLeaderboardPage = useCallback(nextPage => {
        controllerRef.current?.setLeaderboardPage(nextPage)
    }, [])

    const setLeaderboardCycle = useCallback(cycleId => {
        controllerRef.current?.setLeaderboardCycle(cycleId)
    }, [])

    const setPredictionsCycle = useCallback(cycleId => {
        controllerRef.current?.setPredictionsCycle(cycleId)
    }, [])

    const refreshLeaderboard = useCallback(() => {
        return controllerRef.current?.refreshLeaderboard()
    }, [])

    const refreshEligibility = useCallback(() => {
        return controllerRef.current?.refreshEligibility()
    }, [])

    const clearSubmissionNotice = useCallback(() => {
        controllerRef.current?.clearSubmissionNotice()
    }, [])

    return {
        ...state,
        submitPrediction,
        setLeaderboardPage,
        setLeaderboardCycle,
        setPredictionsCycle,
        refreshLeaderboard,
        refreshEligibility,
        clearSubmissionNotice
    }
}
