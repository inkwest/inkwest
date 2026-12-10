import { describe, it, expect, beforeEach } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import { ArtifactCards } from './ArtifactCards';
import { MessageBubble } from './MessageBubble';
import { MessageList } from './MessageList';
import { API_URL } from '@/services/api';
import { useSettingsStore } from '@/store/settings';
import type { ArtifactFile, Message } from '@/types/api';

const AID = 'f'.repeat(32);
const base = `${API_URL}/api/sessions/sess-1/artifacts/${AID}`;

const html: ArtifactFile = { name: 'report.html', content_type: 'text/html; charset=utf-8', size: 2048 };
const svg: ArtifactFile = { name: 'chart.svg', content_type: 'image/svg+xml', size: 512 };
const pdf: ArtifactFile = { name: 'audit.pdf', content_type: 'application/pdf', size: 3 * 1024 * 1024 };

function renderCards(files: ArtifactFile[]) {
  return render(<ArtifactCards sessionId="sess-1" artifactId={AID} files={files} />);
}

function expectIsolatedFrame(frame: HTMLElement) {
  expect(frame.getAttribute('sandbox')).toBe('allow-scripts');
  expect(frame.getAttribute('loading')).toBe('lazy');
  expect(frame.getAttribute('title')).toBe('report.html');
  expect(frame.getAttribute('referrerpolicy')).toBe('no-referrer');
  expect(frame.getAttribute('src')).toBe(`${base}/report.html`);
}

describe('ArtifactCards', () => {
  it('008-AC16: HTML renders in a lazy iframe sandboxed to allow-scripts only', () => {
    const { container } = renderCards([html]);
    const frames = container.querySelectorAll('iframe');
    expect(frames).toHaveLength(1);
    expectIsolatedFrame(frames[0]);
    // Firefox lets a sandboxed frame steal focus: the inline preview is inert.
    expect(frames[0].hasAttribute('inert')).toBe(true);
  });

  it('008-AC16: no new-tab link; download carries ?download=1', () => {
    const { container } = renderCards([html]);
    expect(container.querySelector('a[target]')).toBeNull();
    const links = screen.getAllByRole('link');
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAccessibleName('Download report.html');
    expect(links[0].getAttribute('href')).toBe(`${base}/report.html?download=1`);
    expect(links[0]).toHaveAttribute('download', 'report.html');
  });

  it('008-AC16: full screen opens a modal with an iframe carrying the same attributes', () => {
    renderCards([html]);
    fireEvent.click(screen.getByRole('button', { name: 'Open report.html full screen (interactive)' }));

    const dialog = screen.getByRole('dialog');
    const frame = dialog.querySelector('iframe');
    expect(frame).not.toBeNull();
    expectIsolatedFrame(frame!);
    // The modal the user opened is the interactive one.
    expect(frame!.hasAttribute('inert')).toBe(false);

    // Keyboard close (the Modal's Escape handler).
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('the full-screen artifact is reachable by keyboard (focus trap includes the iframe)', () => {
    renderCards([html]);
    fireEvent.click(screen.getByRole('button', { name: 'Open report.html full screen (interactive)' }));
    const dialog = screen.getByRole('dialog');
    const close = within(dialog).getByRole('button', { name: 'Close' });
    close.focus();

    // Shift+Tab off the first focusable wraps to the last one: the frame.
    fireEvent.keyDown(close, { key: 'Tab', shiftKey: true });

    expect(document.activeElement).toBe(dialog.querySelector('iframe'));
  });

  it('008-AC15: an SVG renders through <img>, never a frame', () => {
    const { container } = renderCards([svg]);
    expect(container.querySelector('iframe')).toBeNull();
    const img = screen.getByRole('img', { name: 'chart.svg' });
    expect(img.getAttribute('src')).toBe(`${base}/chart.svg`);
    expect(screen.getByRole('link', { name: 'Download chart.svg' }).getAttribute('href')).toBe(
      `${base}/chart.svg?download=1`,
    );
  });

  it('008-AC15: a PDF is a download chip with name and size, no iframe or img', () => {
    const { container } = renderCards([pdf]);
    expect(container.querySelector('iframe')).toBeNull();
    expect(container.querySelector('img')).toBeNull();
    expect(screen.getByText('audit.pdf')).toBeInTheDocument();
    expect(screen.getByText('3.0 MB')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Download audit.pdf' }).getAttribute('href')).toBe(
      `${base}/audit.pdf?download=1`,
    );
  });

  it('encodes the file name in the URL', () => {
    renderCards([{ name: 'a b#.csv', content_type: 'text/csv', size: 1 }]);
    expect(screen.getByRole('link').getAttribute('href')).toBe(`${base}/a%20b%23.csv?download=1`);
  });
});

describe('MessageBubble artifacts row', () => {
  beforeEach(() => {
    useSettingsStore.setState({ showTimestamps: false, showTokenCounts: false });
  });

  it('008-AC2: a history artifacts row renders the card, not the faded event line', () => {
    const row: Message = {
      id: 'row-1',
      session_id: 'sess-1',
      role: 'system',
      content: {
        type: 'session_event',
        subject: 'artifacts',
        action: 'created',
        artifact_id: AID,
        files: [html, pdf],
      },
      created_at: '2026-12-10T10:00:00Z',
    };
    render(<MessageBubble message={row} />);

    const group = screen.getByRole('group', { name: 'Artifacts' });
    expect(group.querySelector('iframe')?.getAttribute('title')).toBe('report.html');
    expect(within(group).getByRole('link', { name: 'Download audit.pdf' })).toBeInTheDocument();
    expect(screen.queryByText(/artifacts created/i)).toBeNull();
  });
});

describe('share page cards', () => {
  const LINK = '0f0f0f0f-0000-4000-8000-000000000001';
  const SIG = 'ab'.repeat(32);
  const shared = `${API_URL}/api/shared/l/${LINK}/artifacts/${AID}`;

  it('008-AC19: share mode routes every URL through the signed route', () => {
    const { container } = render(
      <ArtifactCards sessionId="" artifactId={AID} files={[html, svg, pdf]} share={{ linkId: LINK, sig: SIG }} />,
    );
    expect(container.querySelector('iframe')?.getAttribute('src')).toBe(`${shared}/report.html?sig=${SIG}`);
    expect(screen.getByRole('img', { name: 'chart.svg' }).getAttribute('src')).toBe(
      `${shared}/chart.svg?sig=${SIG}`,
    );
    expect(screen.getAllByRole('link').map((a) => a.getAttribute('href'))).toEqual([
      `${shared}/report.html?sig=${SIG}&download=1`,
      `${shared}/chart.svg?sig=${SIG}&download=1`,
      `${shared}/audit.pdf?sig=${SIG}&download=1`,
    ]);
    // Read-only: preview, full screen and download, nothing else.
    expect(screen.getAllByRole('button').map((b) => b.getAttribute('aria-label'))).toEqual([
      'Open report.html full screen (interactive)',
    ]);
  });

  it('008-AC19: a shared artifacts row (link_id + sig) renders signed URLs', () => {
    const row: Message = {
      id: 'row-1',
      session_id: '',
      role: 'system',
      content: {
        type: 'session_event',
        subject: 'artifacts',
        action: 'created',
        artifact_id: AID,
        files: [html],
        link_id: LINK,
        sig: SIG,
      },
      created_at: 'x',
    };
    const { container } = render(<MessageList messages={[row]} />);
    expect(container.querySelector('iframe')?.getAttribute('src')).toBe(`${shared}/report.html?sig=${SIG}`);
  });
});

describe('MessageList artifacts key', () => {
  it('the history row replacing the live card keeps the same iframe (no reload)', () => {
    const content = {
      type: 'session_event' as const,
      subject: 'artifacts',
      action: 'created',
      artifact_id: AID,
      files: [html],
    };
    const live: Message = { id: `artifacts-${AID}`, session_id: 'sess-1', role: 'system', content, created_at: 'x' };
    const { container, rerender } = render(<MessageList messages={[live]} />);
    const before = container.querySelector('iframe');

    rerender(<MessageList messages={[{ ...live, id: 'db-row-1' }]} />);

    expect(container.querySelector('iframe')).toBe(before);
  });
});
