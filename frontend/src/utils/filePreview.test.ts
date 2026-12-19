import { describe, it, expect } from 'vitest'
import { htmlPreviewUrl, isHtmlFile } from './filePreview'

describe('isHtmlFile', () => {
  it('matches html and htm extensions case-insensitively', () => {
    expect(isHtmlFile('html')).toBe(true)
    expect(isHtmlFile('.HTM')).toBe(true)
    expect(isHtmlFile('', 'report.HTML')).toBe(true)
    expect(isHtmlFile('txt', 'report.html')).toBe(false)
    expect(isHtmlFile(null, 'notes.md')).toBe(false)
  })
})

describe('htmlPreviewUrl', () => {
  it('builds tracked and untracked preview-tab URLs', () => {
    expect(htmlPreviewUrl(5, 'characters/report.html')).toBe(
      '/html-preview?file=5&path=characters%2Freport.html',
    )
    expect(htmlPreviewUrl(null, 'characters/raw.htm')).toBe(
      '/html-preview?path=characters%2Fraw.htm',
    )
    expect(htmlPreviewUrl()).toBe('/html-preview')
  })
})
