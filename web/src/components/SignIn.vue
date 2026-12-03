<script setup lang="ts">
import { computed, ref } from 'vue'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const username = ref('')
const password = ref('')

const message = computed<string | null>(() => {
  if (auth.status === 'unavailable') return 'Sign-in is not set up on this server.'
  if (auth.status === 'unreachable') return "Couldn't reach the server. Check your connection, then retry."
  const d = auth.demoRefusal
  if (d) {
    if (d.kind === 'full') return 'The demo is full for today. Try again tomorrow.'
    if (d.kind === 'off') return 'The demo is not available on this server.'
    return `The demo could not start: ${d.message}`
  }
  const r = auth.refusal
  if (!r) return null
  switch (r.kind) {
    case 'invalid':
      return 'Wrong username or password.'
    case 'locked': {
      const minutes = Math.max(1, Math.ceil(r.retryAfterSeconds / 60))
      return `Too many failed attempts. Try again in ${minutes} minute${minutes === 1 ? '' : 's'}.`
    }
    case 'busy':
      return 'The server is busy. Try again in a moment.'
    case 'unavailable':
      return 'Sign-in is not set up on this server.'
    default:
      return `Sign-in failed: ${r.message}`
  }
})

const canSubmit = computed(
  () => !auth.submitting && auth.status === 'signed-out' && username.value.trim() !== '' && password.value !== '',
)

async function submit() {
  if (!canSubmit.value) return
  const ok = await auth.signIn(username.value.trim(), password.value)
  password.value = ''
  if (!ok) return
  username.value = ''
}
</script>

<template>
  <div
    class="flex w-screen items-center justify-center bg-gray-50 px-4 text-gray-800 dark:bg-gray-900 dark:text-gray-200"
    style="height: 100dvh; min-height: 100dvh"
  >
    <form
      class="w-full max-w-sm rounded-lg border border-gray-200 bg-white p-6 shadow-sm dark:border-gray-700 dark:bg-gray-800"
      aria-labelledby="sign-in-heading"
      @submit.prevent="submit"
    >
      <h1 id="sign-in-heading" class="mb-1 text-xl font-semibold">SRE Agent</h1>
      <p class="mb-5 text-base text-gray-600 dark:text-gray-400">Sign in to continue.</p>

      <template v-if="auth.status === 'signed-out'">
        <label for="sign-in-username" class="mb-1 block text-sm font-medium">Username</label>
        <input
          id="sign-in-username"
          v-model="username"
          type="text"
          name="username"
          autocomplete="username"
          autocapitalize="none"
          spellcheck="false"
          required
          class="mb-4 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-base text-gray-900 focus:border-blue-500 focus:outline-none dark:border-gray-600 dark:bg-gray-900 dark:text-gray-100"
        />

        <label for="sign-in-password" class="mb-1 block text-sm font-medium">Password</label>
        <input
          id="sign-in-password"
          v-model="password"
          type="password"
          name="password"
          autocomplete="current-password"
          required
          class="mb-4 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-base text-gray-900 focus:border-blue-500 focus:outline-none dark:border-gray-600 dark:bg-gray-900 dark:text-gray-100"
        />
      </template>

      <p
        v-if="message"
        role="alert"
        class="mb-4 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-800 dark:border-red-900 dark:bg-red-950 dark:text-red-200"
      >
        {{ message }}
      </p>

      <button
        v-if="auth.status === 'signed-out'"
        type="submit"
        :disabled="!canSubmit"
        :aria-busy="auth.submitting"
        class="w-full cursor-pointer rounded-lg bg-blue-600 px-4 py-2 text-base font-medium text-white hover:bg-blue-500 disabled:cursor-not-allowed"
        :class="{ 'disabled:opacity-40': !auth.submitting }"
      >
        {{ auth.submitting ? 'Signing in…' : 'Sign in' }}
      </button>

      <template v-if="auth.status === 'signed-out' && auth.demoAvailable">
        <div class="my-4 flex items-center gap-3 text-sm text-gray-500 dark:text-gray-400" aria-hidden="true">
          <hr class="flex-1 border-gray-200 dark:border-gray-700" />
          or
          <hr class="flex-1 border-gray-200 dark:border-gray-700" />
        </div>
        <button
          type="button"
          :disabled="auth.submitting"
          aria-describedby="sign-in-demo-hint"
          class="w-full cursor-pointer rounded-lg border border-gray-300 px-4 py-2 text-base text-gray-700 hover:bg-gray-100 disabled:cursor-not-allowed dark:border-gray-600 dark:text-gray-200 dark:hover:bg-gray-700"
          @click="auth.startDemo()"
        >
          Try the demo
        </button>
        <p id="sign-in-demo-hint" class="mt-2 text-sm text-gray-600 dark:text-gray-400">
          Ask about a made-up homelab. No account needed.
        </p>
      </template>
      <button
        v-else
        type="button"
        class="w-full cursor-pointer rounded-lg border border-gray-300 px-4 py-2 text-base text-gray-700 hover:bg-gray-100 dark:border-gray-600 dark:text-gray-200 dark:hover:bg-gray-700"
        @click="auth.check()"
      >
        Retry
      </button>
    </form>
  </div>
</template>
