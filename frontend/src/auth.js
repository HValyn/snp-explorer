// Who is logged in. The session itself is an HttpOnly cookie that JavaScript can't read, so the
// backend is asked (/api/auth/me). This only decides what to show; the backend enforces access.
import { ref } from 'vue'
import { API_BASE } from './config.js'

export const currentUser = ref(null)   // username, or null
let checked = false

// Leaving always reloads the page, so no results stay in memory for the next user of this tab.
export const nav = { reload: (url) => window.location.assign(url) }

export async function checkLogin() {
  if (checked) return currentUser.value
  try {
    const resp = await fetch(`${API_BASE}/api/auth/me`)
    if (resp.ok) currentUser.value = (await resp.json()).username
    checked = resp.ok || resp.status === 401   // anything else: ask again next time
  } catch { /* backend unreachable: treated as logged out, asked again next time */ }
  return currentUser.value
}

// Throws an Error with a message for the user when login fails.
export async function login(username, password) {
  let resp
  try {
    resp = await fetch(`${API_BASE}/api/auth/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    })
  } catch {
    throw new Error('Could not reach the server. Is the backend running?')
  }
  const body = await resp.json().catch(() => ({}))
  if (!resp.ok) throw new Error(body.error || 'Could not reach the server. Is the backend running?')
  currentUser.value = body.username
  checked = true
}

// Throws if the server didn't confirm: the session would still be open.
export async function logout() {
  const resp = await fetch(`${API_BASE}/api/auth/logout`, { method: 'POST' })
  if (!resp.ok) throw new Error(`Logout failed (${resp.status})`)
  nav.reload('/login')
}

// fetch() for every other API call: goes to the login page when the session has ended.
export async function apiFetch(url, options) {
  const resp = await fetch(url, options)
  if (resp.status === 401) {
    nav.reload('/login?expired=1')
    throw new Error('Your session has ended. Please sign in again.')
  }
  return resp
}
