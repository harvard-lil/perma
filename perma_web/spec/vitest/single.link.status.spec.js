import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

describe('Capture status below the fixed header', () => {
  let registrations
  beforeEach(() => {
    registrations = vi.spyOn(window, 'addEventListener')
  })

  afterEach(() => {
    document.body.innerHTML = ''
    for (const [type, listener] of registrations.mock.calls) {
      if (type === 'resize') window.removeEventListener(type, listener)
    }
    registrations.mockRestore()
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

    height = 190
    window.dispatchEvent(new Event('resize'))
    await vi.waitFor(() => {
      expect(parseInt(message.style.marginTop)).toBeGreaterThan(height)
      expect(parseInt(message.style.marginTop)).toBeLessThan(310)
    })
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
