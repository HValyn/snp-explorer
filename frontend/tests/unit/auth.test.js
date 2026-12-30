import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const reply = (status, body = {}) => ({ ok: status < 400, status, json: async () => body })

let auth
beforeEach(async () => {
  vi.resetModules()             // auth.js remembers the login; start each test fresh
  auth = await import('../../src/auth.js')
  auth.nav.reload = vi.fn()
})
afterEach(() => vi.unstubAllGlobals())

const stubFetch = (fn) => {
  const mock = vi.fn(fn)
  vi.stubGlobal('fetch', mock)
  return mock
}

describe('checkLogin', () => {
  it('asks the backend once and remembers the user', async () => {
    const mock = stubFetch(async () => reply(200, { username: 'ana' }))
    expect(await auth.checkLogin()).toBe('ana')
    expect(await auth.checkLogin()).toBe('ana')
    expect(mock).toHaveBeenCalledTimes(1)
  })

  it('is null when not logged in', async () => {
    stubFetch(async () => reply(401))
    expect(await auth.checkLogin()).toBeNull()
  })

  it('asks again after the backend was unreachable', async () => {
    stubFetch(async () => { throw new TypeError('Failed to fetch') })
    expect(await auth.checkLogin()).toBeNull()
    stubFetch(async () => reply(200, { username: 'ana' }))
    expect(await auth.checkLogin()).toBe('ana')
  })
})

describe('login', () => {
  it('sets the current user', async () => {
    stubFetch(async () => reply(200, { username: 'ana' }))
    await auth.login('Ana', 'pw')
    expect(auth.currentUser.value).toBe('ana')
  })

  it('passes on the server message', async () => {
    stubFetch(async () => reply(429, { error: 'Too many attempts.' }))
    await expect(auth.login('ana', 'pw')).rejects.toThrow('Too many attempts.')
    expect(auth.currentUser.value).toBeNull()
  })
})

describe('logout', () => {
  it('reloads the page so no results stay in memory', async () => {
    stubFetch(async () => reply(200))
    await auth.logout()
    expect(auth.nav.reload).toHaveBeenCalledWith('/login')
  })

  it('does not pretend to log out when the server fails', async () => {
    stubFetch(async () => reply(500))
    await expect(auth.logout()).rejects.toThrow()
    expect(auth.nav.reload).not.toHaveBeenCalled()
  })
})

describe('apiFetch', () => {
  it('returns normal and error responses unchanged', async () => {
    stubFetch(async () => reply(404))
    expect((await auth.apiFetch('/api/x')).status).toBe(404)
    expect(auth.nav.reload).not.toHaveBeenCalled()
  })

  it('goes to the login page when the session has ended', async () => {
    stubFetch(async () => reply(401))
    await expect(auth.apiFetch('/api/x')).rejects.toThrow('session has ended')
    expect(auth.nav.reload).toHaveBeenCalledWith('/login?expired=1')
  })
})

describe('router guard', () => {
  it.each([
    [401, '/batch-report', '/login'],
    [200, '/batch-report', '/batch-report'],
    [200, '/login', '/'],
  ])('with /me answering %i, %s leads to %s', async (status, path, expected) => {
    window.scrollTo = () => {}
    stubFetch(async () => reply(status, { username: 'ana' }))
    const { default: router } = await import('../../src/router/index.js')
    await router.push(path)
    expect(router.currentRoute.value.path).toBe(expected)
  })
})
