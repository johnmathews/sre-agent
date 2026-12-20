// The answer's text streams in as the model writes it (`answer_delta`), is
// withdrawn when a tool call follows it (`answer_reset`), and is replaced by
// the closing `answer` event, which stays the source of truth.
//
// `route.fulfill` delivers a whole body at once, so these tests swap
// `window.fetch` for /api/ask/stream with a stream the test writes to event by
// event while it stays open. Every other route still goes to `mockBackend`.

import { test, expect, type Page } from '@playwright/test'
import {
  installRecoveryRoute,
  mockBackend,
  overrideAskStream,
  resetRecoveryFixtures,
  type SseEvent,
} from './fixtures'

interface ControlledStream {
  push(events: SseEvent[]): void
  close(): void
  fail(): void
}

declare global {
  interface Window {
    /** The latest /api/ask/stream response body, written by the test. */
    __sse?: ControlledStream
    /** How many /api/ask/stream requests the page has made. */
    __sseCount?: number
  }
}

async function installControlledStream(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const realFetch = window.fetch.bind(window)
    window.__sseCount = 0
    window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
      const url =
        typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.includes('/api/ask/stream')) return realFetch(input, init)
      const encoder = new TextEncoder()
      let ctrl!: ReadableStreamDefaultController<Uint8Array>
      const body = new ReadableStream<Uint8Array>({
        start(c) {
          ctrl = c
        },
      })
      window.__sse = {
        push: (events) => {
          for (const e of events) ctrl.enqueue(encoder.encode(`data: ${JSON.stringify(e)}\n\n`))
        },
        close: () => ctrl.close(),
        // What Safari reports when a network handoff kills the socket mid-reply.
        fail: () => ctrl.error(new TypeError('Load failed')),
      }
      window.__sseCount = (window.__sseCount ?? 0) + 1
      return Promise.resolve(
        new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
      )
    }
  })
}

async function waitForStream(page: Page, count = 1): Promise<void> {
  await page.waitForFunction((n) => (window.__sseCount ?? 0) >= n, count)
}

async function push(page: Page, events: SseEvent[]): Promise<void> {
  await page.evaluate((evs) => window.__sse!.push(evs), events)
}

async function send(page: Page, question: string): Promise<void> {
  await page.getByPlaceholder('Ask about your infrastructure…').fill(question)
  await page.getByRole('button', { name: 'Send' }).click()
}

test.beforeEach(() => resetRecoveryFixtures())

test.describe('answer text streams while it is written', () => {
  test('the first words show while the stream is still open, then the answer replaces them', async ({
    page,
  }) => {
    await mockBackend(page)
    await installControlledStream(page)
    await page.goto('/')
    await send(page, 'is minecraft ok?')
    await waitForStream(page)

    await push(page, [
      { type: 'status', content: 'Thinking...' },
      { type: 'answer_delta', content: 'Minecraft is ' },
      { type: 'answer_delta', content: 'up and **heal' },
    ])

    const streaming = page.getByTestId('streaming-answer')
    await expect(streaming).toContainText('Minecraft is up and')
    // The stream has not ended: the Stop button is still there.
    await expect(page.getByRole('button', { name: 'Stop' })).toBeVisible()

    await push(page, [
      { type: 'answer', content: 'Minecraft is up and **healthy**.', session_id: 'mc000001' },
    ])
    await page.evaluate(() => window.__sse!.close())

    await expect(page.locator('strong').filter({ hasText: 'healthy' })).toBeVisible()
    await expect(streaming).toHaveCount(0)
    await expect(page.getByText('Minecraft is up and')).toHaveCount(1)
    await expect(page.getByRole('button', { name: 'Send' })).toBeVisible()
  })

  test('streamed text does not pull a reader who scrolled up back to the bottom', async ({
    page,
  }) => {
    await mockBackend(page)
    await installControlledStream(page)
    await page.goto('/')
    await send(page, 'is minecraft ok?')
    await waitForStream(page)

    const longText = Array.from({ length: 80 }, (_, i) => `Line ${i} of the answer.`).join('\n\n')
    await push(page, [{ type: 'answer_delta', content: longText }])
    await expect(page.getByTestId('streaming-answer')).toContainText('Line 79 of the answer.')

    const area = page.locator('.chat-scroll-area')
    // At the bottom, new text follows.
    await expect
      .poll(() => area.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight))
      .toBeLessThan(5)

    await area.evaluate((el) => (el.scrollTop = 0))
    await push(page, [{ type: 'answer_delta', content: '\n\nOne more line.' }])
    await expect(page.getByTestId('streaming-answer')).toContainText('One more line.')
    await expect.poll(() => area.evaluate((el) => el.scrollTop)).toBe(0)
  })

  test('answer_reset withdraws text written before a tool call', async ({ page }) => {
    await mockBackend(page)
    await installControlledStream(page)
    await page.goto('/')
    await send(page, 'is minecraft ok?')
    await waitForStream(page)

    const streaming = page.getByTestId('streaming-answer')
    await push(page, [{ type: 'answer_delta', content: 'Let me check the exporter' }])
    await expect(streaming).toContainText('Let me check the exporter')

    await push(page, [
      { type: 'answer_reset', content: '' },
      { type: 'tool_start', content: 'Checking containers — minecraft' },
    ])
    await expect(streaming).toHaveCount(0)

    await push(page, [
      { type: 'tool_end', content: 'Checking containers — minecraft' },
      { type: 'answer_delta', content: 'All good.' },
    ])
    await expect(streaming).toHaveText('All good.')

    await push(page, [{ type: 'answer', content: 'All good.', session_id: 'mc000002' }])
    await page.evaluate(() => window.__sse!.close())
    await expect(page.getByText('Let me check the exporter')).toHaveCount(0)
    await expect(page.getByText('All good.')).toHaveCount(1)
  })

  test('a stream that drops after deltas still recovers the full saved answer', async ({
    page,
  }) => {
    await mockBackend(page)
    await overrideAskStream(page, {
      kind: 'midstream-abort',
      times: 5,
      preAbortEvents: [
        { type: 'status', content: 'Thinking...' },
        { type: 'answer_delta', content: 'Partial words of the' },
      ],
    })
    await installRecoveryRoute(page, {
      matchAny: {
        userQuestion: 'recover after deltas',
        assistantAnswer: 'Recovered: the full answer from the server.',
      },
    })
    await page.goto('/')
    await send(page, 'recover after deltas')

    await expect(page.getByText('Recovered: the full answer from the server.')).toBeVisible({
      timeout: 10_000,
    })
    await expect(page.getByText('Partial words of the')).toHaveCount(0)
    await expect(page.getByRole('alert')).toHaveCount(0)
  })

  test('a retry after a dropped stream starts the streamed text afresh', async ({ page }) => {
    await mockBackend(page) // recovery finds nothing: the random session id is not in the fixtures
    await installControlledStream(page)
    await page.goto('/')
    await send(page, 'retry after deltas')
    await waitForStream(page)

    const streaming = page.getByTestId('streaming-answer')
    await push(page, [{ type: 'answer_delta', content: 'Stale partial' }])
    await expect(streaming).toContainText('Stale partial')
    await page.evaluate(() => window.__sse!.fail())

    await waitForStream(page, 2)
    await push(page, [{ type: 'answer_delta', content: 'Fresh text' }])
    await expect(streaming).toHaveText('Fresh text')

    await push(page, [{ type: 'answer', content: 'Fresh text, finished.', session_id: 'mc000003' }])
    await page.evaluate(() => window.__sse!.close())
    await expect(page.getByText('Fresh text, finished.')).toBeVisible()
    await expect(page.getByRole('alert')).toHaveCount(0)
  })
})

// #110: tools run in parallel, and two calls of one tool share a name and a
// label, so each tool's duration must come from its own start, paired by
// `tool_id`. The page clock makes the durations exact.
test.describe('tool durations', () => {
  const label = 'Checking the time'

  /** The completed-tool rows for `label`, in the order the tools ended. */
  function doneRows(page: Page) {
    return page.locator('li').filter({ has: page.locator('code', { hasText: label }) })
  }

  test('parallel calls of one tool each show their own duration', async ({ page }) => {
    await page.clock.install()
    await mockBackend(page)
    await installControlledStream(page)
    await page.goto('/')
    await send(page, 'what time is it?')
    await waitForStream(page)

    const tool = { content: label, tool_name: 'get_current_time' }
    await push(page, [{ type: 'tool_start', ...tool, tool_id: 'toolu_a' }])
    await page.clock.runFor(1_000)
    await push(page, [{ type: 'tool_start', ...tool, tool_id: 'toolu_b' }])
    await page.clock.runFor(2_000)
    await push(page, [{ type: 'tool_end', ...tool, tool_id: 'toolu_a' }]) // A ran 3 s
    await expect(doneRows(page)).toHaveCount(1)
    await page.clock.runFor(3_000)
    await push(page, [{ type: 'tool_end', ...tool, tool_id: 'toolu_b' }]) // B ran 5 s

    await expect(doneRows(page)).toHaveCount(2)
    await expect(doneRows(page).nth(0)).toContainText('(3s)')
    await expect(doneRows(page).nth(1)).toContainText('(5s)')

    await push(page, [{ type: 'answer', content: 'It is 22:00.', session_id: 'mc000004' }])
    await page.evaluate(() => window.__sse!.close())
    await expect(page.getByText('It is 22:00.')).toBeVisible()
  })

  test('a tool event without tool_id still gets a duration (older server)', async ({ page }) => {
    await page.clock.install()
    await mockBackend(page)
    await installControlledStream(page)
    await page.goto('/')
    await send(page, 'what time is it?')
    await waitForStream(page)

    await push(page, [{ type: 'tool_start', content: label }])
    await page.clock.runFor(2_000)
    await push(page, [{ type: 'tool_end', content: label }])

    await expect(doneRows(page)).toHaveCount(1)
    await expect(doneRows(page).nth(0)).toContainText('(2s)')

    await push(page, [{ type: 'answer', content: 'It is 22:00.', session_id: 'mc000005' }])
    await page.evaluate(() => window.__sse!.close())
    await expect(page.getByText('It is 22:00.')).toBeVisible()
  })
})
