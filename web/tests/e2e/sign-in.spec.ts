import { test, expect, type Page } from '@playwright/test'
import {
  mockBackend,
  MOCK_OTHER_USERNAME,
  MOCK_PASSWORD,
  MOCK_USERNAME,
  sampleConversations,
} from './fixtures'

async function fillAndSubmit(page: Page, username: string, password: string) {
  await page.getByLabel('Username').fill(username)
  await page.getByLabel('Password').fill(password)
  await page.getByRole('button', { name: 'Sign in' }).click()
}

async function askAndSeeAnswer(page: Page) {
  await page.getByPlaceholder('Ask about your infrastructure…').fill('How is CPU?')
  await page.getByRole('button', { name: 'Send' }).click()
  await expect(page.getByText('CPU is at')).toBeVisible()
}

/** On a phone the sidebar sits behind the menu button. */
async function openSidebar(page: Page) {
  const open = page.getByRole('button', { name: 'Open sidebar' })
  if (await open.isVisible()) await open.click()
}

test.describe('sign-in', () => {
  test('signed out: shows the form and none of the app', async ({ page }) => {
    await mockBackend(page, { signedIn: false })
    await page.goto('/')

    await expect(page.getByRole('heading', { name: 'SRE Agent', level: 1 })).toBeVisible()
    await expect(page.getByLabel('Username')).toBeVisible()
    await expect(page.getByLabel('Password')).toHaveAttribute('type', 'password')
    await expect(page.getByLabel('Password')).toHaveAttribute('autocomplete', 'current-password')
    await expect(page.getByRole('button', { name: '+ New conversation' })).toHaveCount(0)
    await expect(page.getByPlaceholder('Ask about your infrastructure…')).toHaveCount(0)
  })

  test('signs in, shows the app and the account, then signs out', async ({ page }) => {
    const state = await mockBackend(page, { signedIn: false })
    await page.goto('/')

    await fillAndSubmit(page, MOCK_USERNAME, MOCK_PASSWORD)
    await expect(page.getByPlaceholder('Ask about your infrastructure…')).toBeVisible()
    await openSidebar(page)

    await expect(page.getByRole('button', { name: '+ New conversation' })).toBeVisible()
    await expect(page.getByText(sampleConversations[0].title).first()).toBeVisible()
    await expect(page.locator('aside').getByText(`Signed in as ${MOCK_USERNAME}`)).toBeVisible()
    expect(state.logins).toEqual([{ username: MOCK_USERNAME, password: MOCK_PASSWORD }])

    await page.getByRole('button', { name: 'Sign out' }).click()
    await expect(page.getByLabel('Username')).toBeVisible()
    await expect(page.getByLabel('Password')).toHaveValue('')
    expect(state.account).toBeNull()
  })

  test('wrong password: says so and clears the password', async ({ page }) => {
    await mockBackend(page, { signedIn: false })
    await page.goto('/')

    await fillAndSubmit(page, MOCK_USERNAME, 'not it')

    await expect(page.getByRole('alert')).toHaveText('Wrong username or password.')
    await expect(page.getByLabel('Password')).toHaveValue('')
    await expect(page.getByLabel('Username')).toHaveValue(MOCK_USERNAME)
  })

  test('locked: tells how long to wait', async ({ page }) => {
    await mockBackend(page, {
      signedIn: false,
      loginRefusal: { status: 423, detail: { reason: 'locked', message: 'Too many failed attempts', retry_after: 840 } },
    })
    await page.goto('/')

    await fillAndSubmit(page, MOCK_USERNAME, MOCK_PASSWORD)

    await expect(page.getByRole('alert')).toHaveText('Too many failed attempts. Try again in 14 minutes.')
  })

  test('server without accounts store: says sign-in is not set up', async ({ page }) => {
    await mockBackend(page, {
      meFailure: { status: 503, detail: { reason: 'auth_unavailable', message: 'Login is not set up' } },
    })
    await page.goto('/')

    await expect(page.getByRole('alert')).toHaveText('Sign-in is not set up on this server.')
    await expect(page.getByLabel('Username')).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'Retry' })).toBeVisible()
  })

  test('signing out clears the chat on screen', async ({ page }) => {
    await mockBackend(page)
    await page.goto('/')
    await askAndSeeAnswer(page)

    await openSidebar(page)
    await page.getByRole('button', { name: 'Sign out' }).click()
    await fillAndSubmit(page, MOCK_USERNAME, MOCK_PASSWORD)

    await expect(page.getByRole('heading', { name: 'Ask about your infrastructure' })).toBeVisible()
    await expect(page.getByText('CPU is at')).toHaveCount(0)
  })

  test('another account signing in after a session ends sees nothing of the last one', async ({ page }) => {
    const state = await mockBackend(page)
    await page.goto('/')
    await askAndSeeAnswer(page)

    state.account = null // the session ends on the server
    await openSidebar(page)
    await page.locator('aside').getByTitle('Refresh').click()
    await fillAndSubmit(page, MOCK_OTHER_USERNAME, MOCK_PASSWORD)

    await expect(page.getByRole('heading', { name: 'Ask about your infrastructure' })).toBeVisible()
    await expect(page.getByText('CPU is at')).toHaveCount(0)
    await openSidebar(page)
    await expect(page.locator('aside').getByText(`Signed in as ${MOCK_OTHER_USERNAME}`)).toBeVisible()
  })

  test('a session that ends mid-use returns to the sign-in form', async ({ page }) => {
    const state = await mockBackend(page)
    await page.goto('/')
    await expect(page.getByPlaceholder('Ask about your infrastructure…')).toBeVisible()
    await openSidebar(page)

    state.account = null // the server ended the session (expired, or signed out elsewhere)
    await page.locator('aside').getByTitle('Refresh').click()

    await expect(page.getByLabel('Username')).toBeVisible()
  })
})
