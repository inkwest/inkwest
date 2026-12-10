import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, waitFor, act } from '@testing-library/react';

vi.mock('@/services/api', () => ({
  getSharedConversation: vi.fn(),
  wsBaseUrl: () => 'ws://test',
  // Mirror the real ApiError so the hook's `e instanceof ApiError` branch works.
  ApiError: class ApiError extends Error {
    constructor(
      public readonly status: number,
      message: string
    ) {
      super(message);
      this.name = 'ApiError';
    }
  },
}));

import { getSharedConversation, ApiError } from '@/services/api';
import { useSharedSocket } from './useSharedSocket';
import { useChatStore } from '@/store/chat';

const mockGet = getSharedConversation as unknown as ReturnType<typeof vi.fn>;

let sockets: FakeWS[] = [];

class FakeWS {
  static readonly OPEN = 1;
  readyState = FakeWS.OPEN;
  onopen: (() => void) | null = null;
  onclose: ((e: { code: number }) => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  send = vi.fn();
  close = vi.fn();
  constructor(
    public url: string,
    public protocols?: string | string[]
  ) {
    sockets.push(this);
  }
}

// Ids starting with `a` are persisted answers, the rest user lines.
const msg = (id: string) => ({
  id,
  role: id.startsWith('a') ? 'assistant' : 'user',
  content: id.startsWith('a') ? [{ type: 'text', text: id }] : id,
  created_at: '2026-01-01T00:00:00Z',
});

// What the guest sees: user text, answer text, or the card's artifact id.
function view() {
  return useChatStore.getState().messages.map((m) => {
    if (typeof m.content === 'string') return m.content;
    if (Array.isArray(m.content)) return m.content.map((b) => b.text ?? '').join('');
    return `card:${m.content.artifact_id}`;
  });
}

function snapshot(...ids: string[]) {
  return {
    session_id: 's1',
    title: 'Investigation',
    owner_display_name: 'Owner',
    messages: (ids.length ? ids : ['m1']).map(msg),
  };
}

// Drive the last opened socket's open handler (the hook wires it synchronously).
function openLast() {
  act(() => {
    sockets[sockets.length - 1].onopen?.();
  });
}

function closeLast(code: number) {
  act(() => {
    sockets[sockets.length - 1].onclose?.({ code });
  });
}

describe('useSharedSocket', () => {
  beforeEach(() => {
    mockGet.mockReset();
    sockets = [];
    vi.stubGlobal('WebSocket', FakeWS as unknown as typeof WebSocket);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('loads the transcript then opens the token-authed socket', async () => {
    mockGet.mockResolvedValue(snapshot());
    const { result, unmount } = renderHook(() => useSharedSocket('TOK'));

    await waitFor(() => expect(sockets).toHaveLength(1));
    expect(sockets[0].url).toBe('ws://test/ws/shared/TOK');
    expect(sockets[0].protocols).toBe('inkwest');
    await waitFor(() => expect(result.current.status).toBe('ready'));

    openLast();
    expect(result.current.connection).toBe('live');
    unmount();
  });

  // The regression: a transient close used to be swallowed, freezing the guest's
  // view. Reconnecting must also RE-READ the transcript — the server only replays
  // the turn in flight, so a turn that finished while we were away is REST-only.
  it('re-fetches the transcript and reopens the socket after a transient close', async () => {
    vi.useFakeTimers();
    mockGet.mockResolvedValue(snapshot());
    const { result, unmount } = renderHook(() => useSharedSocket('TOK'));

    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    expect(sockets).toHaveLength(1);
    openLast();

    closeLast(1006); // abnormal closure: proxy idle-timeout, sleep, network blip
    expect(result.current.connection).toBe('reconnecting');

    await act(async () => void (await vi.advanceTimersByTimeAsync(5000))); // ~3s backoff
    expect(sockets).toHaveLength(2);

    const readsBeforeOpen = mockGet.mock.calls.length;
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    // The reattached socket re-reads: whatever completed while it was down is
    // DB-only, since the server replays nothing older than the turn in flight.
    expect(mockGet.mock.calls.length).toBe(readsBeforeOpen + 1);
    expect(result.current.connection).toBe('live');
    expect(result.current.status).toBe('ready');
    unmount();
  });

  it('treats a revoke while viewing as terminal — no reconnect', async () => {
    vi.useFakeTimers();
    mockGet.mockResolvedValue(snapshot());
    const { result, unmount } = renderHook(() => useSharedSocket('TOK'));

    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    const reads = mockGet.mock.calls.length;
    closeLast(4012);

    await act(async () => void (await vi.advanceTimersByTimeAsync(60000)));
    expect(result.current.status).toBe('revoked');
    expect(sockets).toHaveLength(1);
    expect(mockGet.mock.calls.length).toBe(reads); // no reconnect, no further reads
    unmount();
  });

  it('stops retrying when the link is at its concurrent-guest cap', async () => {
    vi.useFakeTimers();
    mockGet.mockResolvedValue(snapshot());
    const { result, unmount } = renderHook(() => useSharedSocket('TOK'));

    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    closeLast(4009);

    await act(async () => void (await vi.advanceTimersByTimeAsync(60000)));
    expect(result.current.connection).toBe('stale');
    expect(sockets).toHaveLength(1);
    unmount();
  });

  it('reports a 404 as revoked', async () => {
    mockGet.mockRejectedValue(new ApiError(404, 'This share link is invalid or has been revoked'));
    const { result, unmount } = renderHook(() => useSharedSocket('TOK'));

    await waitFor(() => expect(result.current.status).toBe('revoked'));
    expect(sockets).toHaveLength(0);
    unmount();
  });

  // A backend blip must not tell an external viewer their link is dead.
  it('keeps a non-404 load failure retryable and distinct from revoked', async () => {
    vi.useFakeTimers();
    mockGet.mockRejectedValue(new Error('gateway down'));
    const { result, unmount } = renderHook(() => useSharedSocket('TOK'));

    // act() so the state update from the rejected load is flushed by React.
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    expect(result.current.status).toBe('error');

    await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
    expect(mockGet.mock.calls.length).toBeGreaterThan(1); // still trying

    // …and it self-heals once the backend answers again.
    mockGet.mockResolvedValue(snapshot());
    await act(async () => void (await vi.advanceTimersByTimeAsync(10000)));
    expect(result.current.status).toBe('ready');
    unmount();
  });

  it('marks the view stale once the reconnect budget is spent', async () => {
    vi.useFakeTimers();
    mockGet.mockRejectedValue(new Error('gateway down'));
    const { result, unmount } = renderHook(() => useSharedSocket('TOK'));

    // Drive attempts across >10 min of virtual time (RECONNECT_BUDGET_MS).
    for (let i = 0; i < 40; i++) {
      await act(async () => void (await vi.advanceTimersByTimeAsync(30000)));
    }
    expect(result.current.connection).toBe('stale');
    unmount();
  });

  // The server replays the turn in flight and nothing older, so the transcript has
  // to be read AFTER the socket registers: a turn that finished in between is
  // DB-only, and a socket that stays healthy would never go back for it.
  it('re-reads the transcript once the socket is live', async () => {
    vi.useFakeTimers();
    mockGet.mockResolvedValueOnce(snapshot('m1')); // read at T0: m2 still running
    mockGet.mockResolvedValue(snapshot('m1', 'm2')); // by T1 it has finished

    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));

    expect(useChatStore.getState().messages.map((m) => m.id)).toEqual(['m1', 'm2']);
    unmount();
  });

  function frame(sock: FakeWS, payload: Record<string, unknown>) {
    act(() => sock.onmessage?.({ data: JSON.stringify(payload) }));
  }

  // The server replays nothing for a turn that ended while the socket was down, so
  // the partial bubble + spinner from the previous socket would otherwise outlive it
  // under the completed answer the re-read brings in.
  it('drops the previous socket\'s partial turn on reopen', async () => {
    vi.useFakeTimers();
    mockGet.mockResolvedValueOnce(snapshot('u1')).mockResolvedValue(snapshot('u1', 'a1'));
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    frame(sockets[0], { type: 'stream_resumed' });
    frame(sockets[0], { type: 'text_delta', content: 'partial' });
    expect(useChatStore.getState().isStreaming).toBe(true);

    closeLast(1006); // dropped mid-turn; the turn finishes while we are away
    await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
    openLast(); // no active turn → the server sends nothing
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));

    const s = useChatStore.getState();
    expect(s.messages.map((m) => m.id)).toEqual(['u1', 'a1']);
    expect(s.isStreaming).toBe(false);
    expect(s.streamingBlocks).toHaveLength(0);
    unmount();
  });

  // The post-open read races the live stream: a `done` (and the user_message before
  // it) landing while that read is in flight would be overwritten by its older
  // transcript, so `done` issues a fresh read.
  it('re-reads at done when a read was in flight, so the finished turn survives', async () => {
    vi.useFakeTimers();
    let resolveSlow: (v: unknown) => void = () => {};
    mockGet
      .mockResolvedValueOnce(snapshot('u1'))
      .mockImplementationOnce(
        () =>
          new Promise((r) => {
            resolveSlow = r;
          })
      )
      .mockResolvedValue(snapshot('u1', 'u2', 'a2'));
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast(); // slow post-open read starts
    frame(sockets[0], { type: 'user_message', content: 'u2' });
    frame(sockets[0], { type: 'stream_resumed' });
    frame(sockets[0], { type: 'text_delta', content: 'a2' });
    frame(sockets[0], { type: 'done' });
    expect(useChatStore.getState().messages).toHaveLength(3); // u1 + peer u2 + local a2

    const reads = mockGet.mock.calls.length;
    await act(async () => {
      resolveSlow(snapshot('u1')); // superseded: must not win
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(mockGet.mock.calls.length).toBe(reads); // the re-read was issued at `done`
    expect(view()).toEqual(['u1', 'u2', 'a2']);
    unmount();
  });

  it('re-reads at done when a user_message landed during an earlier read', async () => {
    vi.useFakeTimers();
    let resolveSlow: (v: unknown) => void = () => {};
    mockGet
      .mockResolvedValueOnce(snapshot('u1'))
      .mockImplementationOnce(
        () =>
          new Promise((r) => {
            resolveSlow = r;
          })
      )
      .mockResolvedValue(snapshot('u1', 'u2', 'a2'));
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    frame(sockets[0], { type: 'user_message', content: 'u2' });
    await act(async () => {
      resolveSlow(snapshot('u1')); // predates u2: clobbers the peer line
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(useChatStore.getState().messages.map((m) => m.id)).toEqual(['u1']);

    frame(sockets[0], { type: 'text_delta', content: 'a2' });
    frame(sockets[0], { type: 'done' }); // no read in flight now, but the flag is set
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    expect(view()).toEqual(['u1', 'u2', 'a2']);
    unmount();
  });

  const AID = 'a'.repeat(32);
  const files = [{ name: 'r.html', content_type: 'text/html', size: 3 }];
  const artifactsRow = (aid: string) => ({
    id: `row-${aid}`,
    role: 'system',
    content: { type: 'session_event', subject: 'artifacts', action: 'created', artifact_id: aid, files },
    created_at: '2026-01-01T00:00:00Z',
  });
  const cardIds = () =>
    useChatStore
      .getState()
      .messages.map((m) => (m.role === 'system' ? `card:${(m.content as { artifact_id: string }).artifact_id}` : m.id));

  it('008-AC19: keeps artifacts rows from the transcript, still drops other system lines', async () => {
    vi.useFakeTimers();
    mockGet.mockResolvedValue({
      ...snapshot(),
      messages: [
        msg('u1'),
        { ...msg('sys'), role: 'system', content: { type: 'session_event', subject: 'context' } },
        artifactsRow(AID),
      ],
    });
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));

    expect(cardIds()).toEqual(['u1', `card:${AID}`]);
    unmount();
  });

  it('008-AC19: a held card waits for done and lands after the answer, once', async () => {
    vi.useFakeTimers();
    mockGet.mockResolvedValue(snapshot('u1'));
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));

    frame(sockets[0], { type: 'stream_resumed' });
    frame(sockets[0], { type: 'text_delta', content: 'done it' });
    const signed = { link_id: 'L1', sig: 'S1' };
    const held = { type: 'artifacts', metadata: { artifact_id: AID, files, held: true, ...signed } };
    frame(sockets[0], held);
    frame(sockets[0], held); // a replayed buffer re-sends it
    expect(cardIds()).toEqual(['u1']);

    frame(sockets[0], { type: 'done' });
    const s = useChatStore.getState();
    expect(s.messages.map((m) => m.role)).toEqual(['user', 'assistant', 'system']);
    expect(cardIds()[2]).toBe(`card:${AID}`);
    // The card carries what builds its signed URL.
    expect(s.messages[2].content).toMatchObject(signed);
    expect(s.pendingArtifacts).toHaveLength(0);
    unmount();
  });

  it('008-AC19: an unheld card (errored turn) shows at once; a later history row does not duplicate it', async () => {
    vi.useFakeTimers();
    mockGet.mockResolvedValueOnce(snapshot('u1'));
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));

    frame(sockets[0], { type: 'artifacts', metadata: { artifact_id: AID, files, held: false } });
    expect(cardIds()).toEqual(['u1', `card:${AID}`]);
    frame(sockets[0], { type: 'artifacts', metadata: { artifact_id: AID, files, held: false } });
    expect(cardIds()).toEqual(['u1', `card:${AID}`]);

    mockGet.mockResolvedValue({ ...snapshot('u1'), messages: [msg('u1'), artifactsRow(AID)] });
    closeLast(1006);
    await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    expect(cardIds()).toEqual(['u1', `card:${AID}`]);
    unmount();
  });

  it('008-AC19: a held card whose done never came does not land under the next turn', async () => {
    vi.useFakeTimers();
    mockGet.mockResolvedValue(snapshot('u1'));
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    frame(sockets[0], { type: 'stream_resumed' });
    frame(sockets[0], { type: 'artifacts', metadata: { artifact_id: AID, files, held: true } });

    closeLast(1006); // `done` lost with the socket; the row was never written
    await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    frame(sockets[1], { type: 'stream_resumed' }); // the next turn
    frame(sockets[1], { type: 'text_delta', content: 'a2' });
    frame(sockets[1], { type: 'done' });

    expect(useChatStore.getState().messages.map((m) => m.role)).toEqual(['user', 'assistant']);
    unmount();
  });

  it('008-AC19: a re-read that predates the artifacts row keeps the live card', async () => {
    vi.useFakeTimers();
    let resolveSlow: (v: unknown) => void = () => {};
    mockGet
      .mockResolvedValueOnce(snapshot('u1'))
      .mockImplementationOnce(
        () =>
          new Promise((r) => {
            resolveSlow = r;
          })
      )
      // The row is written after `done`: the re-read at done still lacks it.
      .mockResolvedValue(snapshot('u1', 'a1'));
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast(); // slow post-open read in flight
    frame(sockets[0], { type: 'stream_resumed' });
    frame(sockets[0], { type: 'text_delta', content: 'a1' });
    frame(sockets[0], { type: 'artifacts', metadata: { artifact_id: AID, files, held: true } });
    frame(sockets[0], { type: 'done' }); // re-read issued
    await act(async () => {
      resolveSlow(snapshot('u1'));
      await vi.advanceTimersByTimeAsync(1);
    });

    expect(view()).toEqual(['u1', 'a1', `card:${AID}`]);
    unmount();
  });

  it('008-AC19: a re-read at done that predates the answer keeps answer then card, once', async () => {
    vi.useFakeTimers();
    let resolveSlow: (v: unknown) => void = () => {};
    mockGet
      .mockResolvedValueOnce(snapshot('u1'))
      .mockImplementationOnce(
        () =>
          new Promise((r) => {
            resolveSlow = r;
          })
      )
      // CLI / inkwest-agent: neither the answer nor the artifacts row is written at `done`.
      .mockResolvedValueOnce(snapshot('u1', 'u2'))
      .mockResolvedValue({ ...snapshot('u1', 'u2', 'a2'), messages: [msg('u1'), msg('u2'), msg('a2'), artifactsRow(AID)] });
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast(); // slow post-open read in flight
    frame(sockets[0], { type: 'user_message', content: 'u2' });
    frame(sockets[0], { type: 'stream_resumed' });
    frame(sockets[0], { type: 'text_delta', content: 'a2' });
    frame(sockets[0], { type: 'artifacts', metadata: { artifact_id: AID, files, held: true } });
    frame(sockets[0], { type: 'done' }); // re-read issued; it lacks the answer and the row
    await act(async () => {
      resolveSlow(snapshot('u1'));
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(view()).toEqual(['u1', 'u2', 'a2', `card:${AID}`]);

    closeLast(1006); // the next read has both rows: one answer, one card
    await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    expect(view()).toEqual(['u1', 'u2', 'a2', `card:${AID}`]);
    expect(useChatStore.getState().messages.map((m) => m.id).slice(0, 3)).toEqual(['u1', 'u2', 'a2']);
    unmount();
  });

  it('008-AC19: the streamed answer stands in for the turn\'s persisted tool rounds, one read only', async () => {
    vi.useFakeTimers();
    let resolveSlow: (v: unknown) => void = () => {};
    const toolRound = { id: 'r1', role: 'tool_result', content: [{ type: 'tool_result', content: 'pods' }], created_at: '' };
    mockGet
      .mockResolvedValueOnce(snapshot('u1'))
      .mockImplementationOnce(
        () =>
          new Promise((r) => {
            resolveSlow = r;
          })
      )
      // inkwest-agent: intermediate rounds are flushed before `done`, the final one after.
      .mockResolvedValueOnce({ ...snapshot(), messages: [msg('u1'), msg('aTool'), toolRound] })
      .mockResolvedValue({ ...snapshot(), messages: [msg('u1'), msg('aTool'), toolRound, msg('aFinal')] });
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    frame(sockets[0], { type: 'stream_resumed' });
    frame(sockets[0], { type: 'text_delta', content: 'streamed' });
    frame(sockets[0], { type: 'done' });
    await act(async () => {
      resolveSlow(snapshot('u1'));
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(view()).toEqual(['u1', 'streamed']);

    closeLast(1006);
    await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    expect(useChatStore.getState().messages.map((m) => m.id)).toEqual(['u1', 'aTool', 'r1', 'aFinal']);
    unmount();
  });

  it('008-AC19: an unconfirmed live card survives one re-read, not two; a row confirms it once', async () => {
    vi.useFakeTimers();
    mockGet.mockResolvedValue(snapshot('u1'));
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    const reread = async () => {
      closeLast(1006);
      await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
      openLast();
      await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    };

    frame(sockets[0], { type: 'artifacts', metadata: { artifact_id: AID, files, held: false } });
    await reread(); // no row yet: the first read keeps the card
    expect(cardIds()).toEqual(['u1', `card:${AID}`]);
    await reread(); // still no row: its write failed, the card goes
    expect(cardIds()).toEqual(['u1']);

    const BID = 'b'.repeat(32);
    frame(sockets[2], { type: 'artifacts', metadata: { artifact_id: BID, files, held: false } });
    mockGet.mockResolvedValue({ ...snapshot('u1'), messages: [msg('u1'), artifactsRow(BID)] });
    await reread(); // the row confirms it
    await reread();
    expect(cardIds()).toEqual(['u1', `card:${BID}`]);
    unmount();
  });

  // A live answer is tied to its question: the read may stand behind it only while that
  // question is still its last user line.
  async function answeredTurnWithoutRead() {
    vi.useFakeTimers();
    mockGet.mockResolvedValue(snapshot('u1'));
    const hook = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1))); // post-open read done
    frame(sockets[0], { type: 'user_message', content: 'u2' });
    frame(sockets[0], { type: 'stream_resumed' });
    frame(sockets[0], { type: 'text_delta', content: 'a2' });
    frame(sockets[0], { type: 'done' }); // no read in flight: no re-read
    expect(view()).toEqual(['u1', 'u2', 'a2']);
    return hook;
  }

  async function reconnectWith(conv: unknown) {
    mockGet.mockResolvedValue(conv);
    closeLast(1006);
    await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
    openLast();
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
  }

  it('turns missed while away: the reconnect read wins over the stale live answer', async () => {
    const { unmount } = await answeredTurnWithoutRead();
    await reconnectWith(snapshot('u1', 'u2', 'a2', 'u3', 'a3'));
    expect(view()).toEqual(['u1', 'u2', 'a2', 'u3', 'a3']);
    unmount();
  });

  it('a turn running at reconnect does not duplicate the previous answer, even after its done', async () => {
    const { unmount } = await answeredTurnWithoutRead();
    await reconnectWith(snapshot('u1', 'u2', 'a2', 'u3'));
    expect(view()).toEqual(['u1', 'u2', 'a2', 'u3']);
    frame(sockets[1], { type: 'stream_resumed' });
    frame(sockets[1], { type: 'text_delta', content: 'a3' });
    frame(sockets[1], { type: 'done' });
    expect(view()).toEqual(['u1', 'u2', 'a2', 'u3', 'a3']);
    unmount();
  });

  it('a next question landing during the re-read at done keeps the answer and the question', async () => {
    vi.useFakeTimers();
    const slow: Array<(v: unknown) => void> = [];
    const pending = () => new Promise((r) => slow.push(r));
    mockGet
      .mockResolvedValueOnce(snapshot('u1'))
      .mockImplementationOnce(pending) // post-open read
      .mockImplementationOnce(pending); // re-read at done
    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast();
    frame(sockets[0], { type: 'user_message', content: 'u2' });
    frame(sockets[0], { type: 'stream_resumed' });
    frame(sockets[0], { type: 'text_delta', content: 'a2' });
    frame(sockets[0], { type: 'done' });
    frame(sockets[0], { type: 'user_message', content: 'u3' }); // next turn, read still out
    await act(async () => {
      slow[0](snapshot('u1')); // superseded
      slow[1](snapshot('u1', 'u2')); // the answer is not persisted yet
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(view()).toEqual(['u1', 'u2', 'a2', 'u3']);
    unmount();
  });

  it('aborts an in-flight read on unmount', async () => {
    let signal: AbortSignal | undefined;
    mockGet.mockImplementation((_token: string, s: AbortSignal) => {
      signal = s;
      return new Promise(() => {}); // never settles: the read is still in flight
    });

    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await waitFor(() => expect(signal).toBeDefined());
    expect(signal!.aborted).toBe(false);

    unmount();
    expect(signal!.aborted).toBe(true);
  });

  it('a superseded slow read cannot overwrite a fresher transcript', async () => {
    vi.useFakeTimers();
    let resolveSlow: (v: unknown) => void = () => {};
    mockGet
      .mockResolvedValueOnce(snapshot('m1'))
      .mockImplementationOnce(
        () =>
          new Promise((r) => {
            resolveSlow = r;
          })
      )
      .mockResolvedValue(snapshot('m1', 'm2'));

    const { unmount } = renderHook(() => useSharedSocket('TOK'));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    openLast(); // socket 1 opens -> slow read starts
    closeLast(1006);
    await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
    openLast(); // socket 2 opens -> fresh read
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    expect(useChatStore.getState().messages.map((m) => m.id)).toEqual(['m1', 'm2']);

    // The stale read finally answers, long after it was superseded.
    await act(async () => {
      resolveSlow(snapshot('m1'));
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(useChatStore.getState().messages.map((m) => m.id)).toEqual(['m1', 'm2']);
    unmount();
  });
});
