import { defineStore } from 'pinia'
import { ref } from 'vue'
import {
  demoRefusal as toDemoRefusal,
  errorReason,
  getDemoAvailability,
  getMe,
  login as apiLogin,
  logout as apiLogout,
  loginRefusal,
  startDemo as apiStartDemo,
  type DemoRefusal,
  type LoginRefusal,
} from '../api/auth'
import { setSignedOutHandler } from '../api/client'

/**
 * checking:     GET /auth/me in flight (first load)
 * signed-in:    the app shows
 * signed-out:   the sign-in form shows
 * unavailable:  the server has no accounts store (503 auth_unavailable)
 * unreachable:  /auth/me failed for another reason (network, 5xx)
 */
export type AuthStatus = 'checking' | 'signed-in' | 'signed-out' | 'unavailable' | 'unreachable'

/**
 * Start the app over from the server: the chat, the conversation list and
 * every other store hold the last account's data in memory, and a reload is
 * the one way to drop all of it.
 */
const restart = { now: (): void => window.location.reload() }

export const useAuthStore = defineStore('auth', () => {
  const status = ref<AuthStatus>('checking')
  const username = ref<string | null>(null)
  // The account this page has shown data for; another account signing in restarts the page.
  let shownFor: string | null = null
  const refusal = ref<LoginRefusal | null>(null)
  const submitting = ref(false)
  // The public demo (repo root docs/demo.md): whether this server offers it, and whether this session is one.
  const demo = ref(false)
  const demoAvailable = ref(false)
  const demoRefusal = ref<DemoRefusal | null>(null)

  function signedOut(): void {
    username.value = null
    demo.value = false
    status.value = 'signed-out'
    void checkDemo()
  }

  /** Ask whether the demo is on. A failure leaves it off: the owner's form still works. */
  async function checkDemo(): Promise<void> {
    try {
      demoAvailable.value = (await getDemoAvailability()).available
    } catch {
      demoAvailable.value = false
    }
  }

  async function check(): Promise<void> {
    setSignedOutHandler(signedOut)
    status.value = 'checking'
    try {
      const me = await getMe()
      username.value = me.username
      demo.value = me.demo === true
      shownFor = me.username
      status.value = 'signed-in'
    } catch (err) {
      const reason = errorReason(err)
      if (reason === 'auth') signedOut()
      else if (reason === 'auth_unavailable') status.value = 'unavailable'
      else status.value = 'unreachable'
    }
  }

  async function signIn(name: string, password: string): Promise<boolean> {
    submitting.value = true
    refusal.value = null
    try {
      const me = await apiLogin({ username: name, password })
      if (shownFor !== null && shownFor.toLowerCase() !== me.username.toLowerCase()) {
        restart.now() // a different account: show nothing of the last one's
        return true
      }
      username.value = me.username
      shownFor = me.username
      status.value = 'signed-in'
      return true
    } catch (err) {
      refusal.value = loginRefusal(err)
      return false
    } finally {
      submitting.value = false
    }
  }

  async function startDemo(): Promise<void> {
    submitting.value = true
    refusal.value = null
    demoRefusal.value = null
    try {
      await apiStartDemo()
      // Always a fresh page: nothing of an account's data may stay in memory in a demo.
      restart.now()
    } catch (err) {
      demoRefusal.value = toDemoRefusal(err)
    } finally {
      submitting.value = false
    }
  }

  const signOutFailed = ref(false)

  async function signOut(): Promise<void> {
    signOutFailed.value = false
    try {
      await apiLogout()
    } catch (err) {
      // The session may still be live on the server, so stay signed in and say so.
      console.error('sign-out failed', err)
      signOutFailed.value = true
      return
    }
    signedOut()
    restart.now() // drop this account's chat and list from memory
  }

  return {
    status,
    username,
    refusal,
    submitting,
    signOutFailed,
    demo,
    demoAvailable,
    demoRefusal,
    check,
    signIn,
    signOut,
    startDemo,
  }
})
