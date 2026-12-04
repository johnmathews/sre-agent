import { test, expect, type Page } from '@playwright/test'
import { mockBackend } from './fixtures'

// The public demo (repo root docs/demo.md): an anonymous session on a made-up homelab, with the
// account-only parts of the app hidden. The owner picked the layout from a mockup (W12c): the demo
// sits under an "or" on the sign-in card, and a banner over the chat says it is a demo.

const BANNER = 'Demo: the answers come from a demo homelab modelled on my real homelab'

// GET /auth/demo with a daily limit, registered after mockBackend so it answers first.
async function serveDemoLimit(page: Page, dailyQuestions: number | null) {
  await page.route('**/api/auth/demo', (route) => {
    if (route.request().method() !== 'GET') return route.fallback()
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ available: true, daily_questions: dailyQuestions }),
    })
  })
}

async function openSidebar(page: Page) {
  const open = page.getByRole('button', { name: 'Open sidebar' })
  if (await open.isVisible()) await open.click()
}

test.describe('public demo', () => {
  test('demo off: the sign-in screen does not offer it', async ({ page }) => {
    await mockBackend(page, { signedIn: false })
    await page.goto('/')
    await expect(page.getByLabel('Username')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Try the demo' })).toHaveCount(0)
  })

  test('starts the demo from the sign-in card, then shows only what the demo can use', async ({ page }) => {
    const state = await mockBackend(page, { signedIn: false, demoAvailable: true })
    await page.goto('/')

    await expect(page.getByText('Ask about a made-up homelab. No account needed.')).toBeVisible()
    await page.getByRole('button', { name: 'Try the demo' }).click()

    await expect(page.getByText(BANNER)).toBeVisible()
    await expect(page.getByLabel('Username')).toHaveCount(0)
    await expect(page.getByPlaceholder('Ask about the demo homelab…')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Why does immich-server keep restarting?' })).toBeVisible()
    await expect(page.getByText('Runbook search')).toHaveCount(0)

    await openSidebar(page)
    await expect(page.locator('aside').getByText('Demo visitor')).toBeVisible()
    await expect(page.locator('aside').getByRole('button', { name: 'Leave the demo' })).toBeVisible()
    await expect(page.getByPlaceholder(/Search/)).toHaveCount(0)
    await expect(page.locator('aside').getByText(/Session:/)).toHaveCount(0)
    expect(state.demoRefused).toEqual([])
  })

  test('answers a question without touching saved conversations', async ({ page }) => {
    const state = await mockBackend(page, { demoSession: true, demoAvailable: true })
    await page.goto('/')

    await page.getByRole('button', { name: 'Why does immich-server keep restarting?' }).click()
    await page.getByRole('button', { name: 'Send' }).click()
    await expect(page.getByText('CPU is at')).toBeVisible()
    await page.waitForTimeout(300) // a list refresh would follow the answer
    expect(state.demoRefused).toEqual([])
  })

  test("the banner states the server's daily question limit", async ({ page }) => {
    await mockBackend(page, { demoSession: true, demoAvailable: true })
    await serveDemoLimit(page, 4)
    await page.goto('/')
    await expect(page.getByText(BANNER)).toContainText(
      'to avoid leaking confidential data. Up to 4 questions a day.',
    )
  })

  test('a limit of one reads "question"', async ({ page }) => {
    await mockBackend(page, { demoSession: true, demoAvailable: true })
    await serveDemoLimit(page, 1)
    await page.goto('/')
    await expect(page.getByText(BANNER)).toContainText('Up to 1 question a day.')
  })

  test('the banner leaves the limit out when the server does not say it', async ({ page }) => {
    await mockBackend(page, { demoSession: true, demoAvailable: true })
    await serveDemoLimit(page, null)
    await page.goto('/')
    await expect(page.getByText(BANNER)).toBeVisible()
    await expect(page.getByText(BANNER)).not.toContainText('Up to')
  })

  test('leaving the demo ends the session and shows the sign-in card again', async ({ page }) => {
    const state = await mockBackend(page, { demoSession: true, demoAvailable: true })
    await page.goto('/')
    await openSidebar(page)
    await page.getByRole('button', { name: 'Leave the demo' }).click()

    await expect(page.getByLabel('Username')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Try the demo' })).toBeVisible()
    expect(state.account).toBeNull()
  })

  test('a reload keeps the demo', async ({ page }) => {
    await mockBackend(page, { demoSession: true, demoAvailable: true })
    await page.goto('/')
    await expect(page.getByText(BANNER)).toBeVisible()
    await page.reload()
    await expect(page.getByText(BANNER)).toBeVisible()
  })

  test('no more demo sessions today: says so on the sign-in card', async ({ page }) => {
    await mockBackend(page, {
      signedIn: false,
      demoAvailable: true,
      demoRefusal: { status: 429, detail: { reason: 'demo_cap', message: 'Try the demo again tomorrow' } },
    })
    await page.goto('/')
    await page.getByRole('button', { name: 'Try the demo' }).click()
    await expect(page.getByRole('alert')).toHaveText('The demo is full for today. Try again tomorrow.')
    await expect(page.getByLabel('Username')).toBeVisible()
  })

  test("the day's questions are spent: the error says so", async ({ page }) => {
    await mockBackend(page, { demoSession: true, demoAvailable: true })
    await page.route('**/api/ask/stream', (route) =>
      route.fulfill({
        status: 429,
        contentType: 'application/json',
        body: JSON.stringify({ detail: { reason: 'demo_cap', message: 'The demo has answered all it can today' } }),
      }),
    )
    await page.goto('/')
    await page.getByPlaceholder('Ask about the demo homelab…').fill('Which alerts are firing?')
    await page.getByRole('button', { name: 'Send' }).click()
    await expect(page.getByText('The demo is done for today')).toBeVisible()
    await expect(page.getByText('The demo has answered all its questions for today. Try again tomorrow.')).toBeVisible()
  })
})
