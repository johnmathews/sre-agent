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
  // The server's daily question limit for a demo visitor; null until known, and the banner then leaves it out.
  const demoDailyQuestions = ref<number | null>(null)
  const demoRefusal = ref<DemoRefusal | null>(null)

  function signedOut(): void {
    username.value = null
    demo.value = false
    status.value = 'signed-out'
    void checkDemo()
  }

  /**
   * Ask whether the demo is on and how many questions a day it allows. A failure leaves it off and the
   * limit unknown: the owner's form still works, and the banner states no number rather than a wrong one.
   */
  async function checkDemo(): Promise<void> {
    try {
      const availability = await getDemoAvailability()
      demoAvailable.value = availability.available
      demoDailyQuestions.value = typeof availability.daily_questions === 'number' ? availability.daily_questions : null
    } catch {
      demoAvailable.value = false
      demoDailyQuestions.value = null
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
      if (demo.value) void checkDemo() // the banner states the daily limit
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
    demoDailyQuestions,
    demoRefusal,
    check,
    signIn,
    signOut,
    startDemo,
  }
})
