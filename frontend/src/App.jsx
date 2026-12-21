
import { useState, useEffect } from 'react'
import { checkHealth } from './services/api.js'

function App() {
  const [status, setStatus] = useState('loading')

  useEffect(() => {
    async function connectBackend() {
      try {
        const data = await checkHealth()

        if (data.status === 'ok') {
          setStatus('connected')
        } else {
          setStatus('disconnected')
        }
      } catch (error) {
        console.error(error)
        setStatus('disconnected')
      }
    }

    connectBackend()
  }, [])

  return (
    <main>
      <h1>Krikbuzz Live</h1>
      <p>Real-time cricket match centre with AI</p>

      <div className={`status-card ${status}`} role="status">
        {status === 'loading' && 'Connecting to backend...'}
        {status === 'connected' && 'Backend connected'}
        {status === 'disconnected' && 'Backend disconnected'}
      </div>
    </main>
  )
}

export default App
