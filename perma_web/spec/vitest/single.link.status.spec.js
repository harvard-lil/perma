import { afterEach, describe, expect, it, vi } from 'vitest'

describe('Capture status below the fixed header', () => {
  afterEach(() => {
    document.body.innerHTML = ''
    window.onresize = null
    vi.useRealTimers()
    vi.resetModules()
  })

  it('accounts for the new link banner and the details tray without view options', async () => {
    document.body.innerHTML = `
      <header>
        <button id="details-button"></button>
        <div id="collapse-details"></div>
        <div class="banner-status"></div>
      </header>
      <div class="record-message capture-status">Capture pending.</div>
    `
    let height = 170
    Object.defineProperty(document.querySelector('header'), 'offsetHeight', {
      get: () => height,
    })
    await import('../../static/js/single-link.module')
    const message = document.querySelector('.capture-status')
    expect(parseInt(message.style.marginTop)).toBeGreaterThan(height)

    height = 310
    document.querySelector('#details-button').click()
    expect(parseInt(message.style.marginTop)).toBeGreaterThan(height)

    vi.useFakeTimers()
    height = 190
    window.dispatchEvent(new Event('resize'))
    vi.runAllTimers()
    expect(parseInt(message.style.marginTop)).toBeGreaterThan(height)
    expect(parseInt(message.style.marginTop)).toBeLessThan(310)
  })

  it('still sizes successful captures and toggles their controls', async () => {
    document.body.innerHTML = `
      <header>
        <button id="details-button"></button>
        <div id="collapse-details"></div>
        <div class="view-mode"></div>
      </header>
      <div class="capture-wrapper"></div>
    `
    Object.defineProperty(document.querySelector('header'), 'offsetHeight', { value: 125 })
    await import('../../static/js/single-link.module')
    expect(document.querySelector('.capture-wrapper').style.marginTop).toBe('125px')
    document.querySelector('#details-button').click()
    expect(document.querySelector('.view-mode').style.display).toBe('none')
  })
})
