import { createRoot } from 'react-dom/client'
import { App } from './App'
import './index.css'

const savedTheme = localStorage.getItem('dualpath-theme')
const theme = savedTheme === 'light' || savedTheme === 'dark'
  ? savedTheme
  : window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'

document.documentElement.classList.toggle('dark', theme === 'dark')
document.documentElement.dataset.theme = theme

createRoot(document.getElementById('root')!).render(<App initialTheme={theme} />)
