import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, act, fireEvent } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { SharedSessionPage } from './SharedSessionPage';
import { useChatStore } from '@/store/chat';

vi.mock('@/hooks/useSharedSocket', () => ({
  useSharedSocket: () => ({ status: 'ready', connection: 'live', meta: null }),
}));
vi.mock('@/components/chat/StreamingMessage', () => ({ StreamingMessage: () => null }));

const msg = (id: string) => ({ id, session_id: '', role: 'user' as const, content: id, created_at: '' });

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/shared/T']}>
      <Routes>
        <Route path="/shared/:token" element={<SharedSessionPage />} />
      </Routes>
    </MemoryRouter>
  );
}

// jsdom has no layout: geometry is stubbed per scenario on the scroll container.
function geometry(el: HTMLElement, g: { scrollTop: number; scrollHeight: number; clientHeight: number }) {
  for (const [k, v] of Object.entries(g)) Object.defineProperty(el, k, { value: v, configurable: true });
}

describe('SharedSessionPage artifacts', () => {
  afterEach(() => useChatStore.setState({ messages: [] }));

  it('008-AC19: no card URL on the share page carries the page token', () => {
    const TOKEN = 'SECRETPAGETOKEN';
    useChatStore.setState({
      messages: [
        {
          id: 'row-1',
          session_id: '',
          role: 'system',
          content: {
            type: 'session_event',
            subject: 'artifacts',
            action: 'created',
            artifact_id: 'f'.repeat(32),
            files: [
              { name: 'r.html', content_type: 'text/html', size: 3 },
              { name: 'c.png', content_type: 'image/png', size: 3 },
              { name: 'a.pdf', content_type: 'application/pdf', size: 3 },
            ],
            link_id: '0f0f0f0f-0000-4000-8000-000000000001',
            sig: 'ab'.repeat(32),
          },
          created_at: '',
        },
      ],
    });
    const { container } = render(
      <MemoryRouter initialEntries={[`/shared/${TOKEN}`]}>
        <Routes>
          <Route path="/shared/:token" element={<SharedSessionPage />} />
        </Routes>
      </MemoryRouter>
    );
    const urls = [...container.querySelectorAll('[src], [href]')].map(
      (el) => el.getAttribute('src') ?? el.getAttribute('href') ?? ''
    );
    expect(urls.filter((u) => u.includes('/api/shared/l/'))).toHaveLength(5); // frame, img, 3 downloads
    expect(urls.filter((u) => u.includes(TOKEN))).toEqual([]);
  });
});

describe('SharedSessionPage tail-follow', () => {
  const scrollIntoView = vi.fn();
  beforeEach(() => {
    useChatStore.setState({ messages: [] });
    Element.prototype.scrollIntoView = scrollIntoView;
    scrollIntoView.mockClear();
  });
  afterEach(() => useChatStore.setState({ messages: [] }));

  it('follows the tail when a tall message lands while the guest is at the bottom', () => {
    renderPage();
    const el = document.querySelector('.overflow-y-auto') as HTMLElement;
    geometry(el, { scrollTop: 500, scrollHeight: 1000, clientHeight: 500 });
    fireEvent.scroll(el); // sampled at the bottom
    scrollIntoView.mockClear();
    // The appended turn is taller than the threshold: the post-commit distance to the
    // bottom is 600px, which a measurement taken now would misread as "scrolled away".
    geometry(el, { scrollTop: 500, scrollHeight: 1600, clientHeight: 500 });
    act(() => useChatStore.setState({ messages: [msg('u1'), msg('tall')] }));
    expect(scrollIntoView).toHaveBeenCalled();
  });

  it('leaves a guest reading higher up alone when the transcript is re-read', () => {
    renderPage();
    const el = document.querySelector('.overflow-y-auto') as HTMLElement;
    geometry(el, { scrollTop: 0, scrollHeight: 1000, clientHeight: 500 });
    fireEvent.scroll(el); // sampled far from the bottom
    scrollIntoView.mockClear();
    act(() => useChatStore.setState({ messages: [msg('u1'), msg('u2')] }));
    expect(scrollIntoView).not.toHaveBeenCalled();
  });
});
