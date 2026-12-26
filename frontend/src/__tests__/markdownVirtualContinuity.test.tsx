import { afterEach, expect, it } from 'vitest'
import { useLayoutEffect, useRef } from 'react'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MarkdownView } from '../components/common/MarkdownView'

afterEach(() => {
  document.getSelection()?.removeAllRanges()
  cleanup()
})

const body = Array.from({ length: 500 }, (_, i) => '长文段落' + i).join('\n\n')

it('renders an unfinished streamed heading as text until its title arrives', () => {
  const view = render(<MarkdownView content={'首段\n\n## '} />)
  expect(screen.getByText('##')).toBeInTheDocument()
  view.rerender(<MarkdownView content={'首段\n\n## 合成标题'} />)
  expect(screen.getByRole('heading', { name: '合成标题' })).toBeInTheDocument()
})

function article(content = body) {
  return <div className="vera-scroll" data-testid="reader"><MarkdownView content={content} /></div>
}

it('accepts a restored position immediately when a long result mounts inside an existing scroller', () => {
  function Reader({ ready }: { ready: boolean }) {
    const scroll = useRef<HTMLDivElement>(null)
    useLayoutEffect(() => {
      if (!ready) return
      scroll.current!.scrollTop = 44 * 400
      scroll.current!.dispatchEvent(new Event('scroll'))
    }, [ready])
    return <div ref={scroll} className="vera-scroll">
      {ready && <MarkdownView content={body} scrollContainerRef={scroll} />}
    </div>
  }
  const view = render(<Reader ready={false} />)
  view.rerender(<Reader ready />)
  expect(screen.queryByText('长文段落0')).toBeNull()
  expect(screen.getByText('长文段落400')).toBeInTheDocument()
})

it('preserves a native copy selection across a distant scroll without mounting intervening text', () => {
  const { container, rerender } = render(article())
  const selection = document.getSelection()!
  const range = document.createRange()
  range.setStart(screen.getByText('长文段落3').firstChild!, 1)
  range.setEnd(screen.getByText('长文段落4').firstChild!, 4)
  selection.addRange(range)
  fireEvent(document, new Event('selectionchange'))
  const original = selection.toString()
  expect(original).toBe('文段落3长文段落')
  const reader = screen.getByTestId('reader')
  fireEvent.scroll(reader, { target: { scrollTop: 44 * 470 } })
  expect(screen.getByText('长文段落470')).toBeInTheDocument()
  expect(selection.toString()).toBe(original)
  expect(container.querySelectorAll('p').length).toBeLessThan(60)
  selection.removeAllRanges()
  fireEvent(document, new Event('selectionchange'))
  expect(screen.queryByText('长文段落3')).toBeNull()
  rerender(article(body.replace('长文段落470', '新版内容')))
  expect(screen.getByText('新版内容')).toBeInTheDocument()
  expect(reader.scrollTop).toBe(44 * 470)
})

it('includes the whole document in a native select-all and drops old content on replacement', () => {
  const { container, rerender } = render(article())
  const reader = screen.getByTestId('reader')
  fireEvent.scroll(reader, { target: { scrollTop: 44 * 250 } })
  const selection = document.getSelection()!
  selection.selectAllChildren(container.querySelector('.vera-md')!)
  fireEvent(document, new Event('selectionchange'))
  expect(selection.toString()).toBe(body.replaceAll('\n', ''))
  rerender(article('替换后的新内容'))
  expect(container.textContent).toBe('替换后的新内容')
  expect(selection.toString()).not.toContain('长文段落')
})
