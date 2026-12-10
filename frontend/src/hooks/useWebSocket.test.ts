import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useWebSocket } from './useWebSocket';
import { useChatStore } from '@/store/chat';
import { useSessionsStore } from '@/store/sessions';
import { ChatWebSocket } from '@/services/websocket';
import type { Message, Session } from '@/types/api';

const failedMessage: Message = {
  id: 'm1',
  session_id: 'session-1',
  role: 'user',
  content: 'analyze the cluster',
  created_at: '2026-01-01T00:00:00Z',
  status: 'error',
  is_retryable: true,
  error_message: 'boom',
};

vi.mock('@/services/websocket', () => {
  class MockChatWebSocket {
    // Track instances so tests can drive lifecycle frames into the live hook.
    static instances: MockChatWebSocket[] = [];
    private listeners: Set<(event: unknown) => void> = new Set();

    constructor(public sessionId: string) {
      MockChatWebSocket.instances.push(this);
    }

    emit(event: unknown) {
      for (const listener of this.listeners) listener(event);
    }

    connect() {
      setTimeout(() => this.emit({ type: 'connected' }), 0);
    }

    disconnect() {
      this.emit({ type: 'disconnected' });
    }

    subscribe(fn: (event: unknown) => void) {
      this.listeners.add(fn);
      return () => {
        this.listeners.delete(fn);
      };
    }

    // eslint-disable-next-line @typescript-eslint/no-unused-vars
    sendMessage(_content: string) {
      // no-op in mock
    }

    // Mirrors the real service: returns whether the frame actually went out.
    // Tests flip this to simulate a closed/reconnecting socket.
    retryShouldSend = true;
    sendRetry() {
      return this.retryShouldSend;
    }

    compactShouldSend = true;
    sendCompact() {
      return this.compactShouldSend;
    }
  }

  return { ChatWebSocket: MockChatWebSocket };
});

// The mock above replaces the real ChatWebSocket; cast to reach its test hooks.
const MockWS = ChatWebSocket as unknown as {
  instances: Array<{ emit: (event: unknown) => void }>;
};

describe('useWebSocket', () => {
  beforeEach(() => {
    MockWS.instances.length = 0;
    useChatStore.getState().clearStreamingMessage();
    useChatStore.setState({
      messages: [],
      streamingMessage: '',
      streamingBlocks: [],
      queuedMessages: [],
      isConnected: false,
      isReconnecting: false,
      isStreaming: false,
      resumingTurn: false,
      error: null,
    });
  });

  it('returns sendMessage function', () => {
    const { result } = renderHook(() => useWebSocket('session-1'));
    expect(typeof result.current.sendMessage).toBe('function');
  });

  it('exposes isConnected state', () => {
    const { result } = renderHook(() => useWebSocket('session-1'));
    expect(typeof result.current.isConnected).toBe('boolean');
  });

  it('exposes isStreaming state', () => {
    const { result } = renderHook(() => useWebSocket('session-1'));
    expect(typeof result.current.isStreaming).toBe('boolean');
  });

  it('exposes error state', () => {
    const { result } = renderHook(() => useWebSocket('session-1'));
    expect(result.current.error).toBeNull();
  });

  it('sendMessage adds user message to store', () => {
    const { result } = renderHook(() => useWebSocket('session-1'));

    act(() => {
      result.current.sendMessage('hello');
    });

    const messages = useChatStore.getState().messages;
    expect(messages.length).toBe(1);
    expect(messages[0].role).toBe('user');
    expect(messages[0].content).toBe('hello');
  });

  it('sendMessage sets isStreaming to true', () => {
    const { result } = renderHook(() => useWebSocket('session-1'));

    act(() => {
      result.current.sendMessage('test');
    });

    expect(useChatStore.getState().isStreaming).toBe(true);
  });

  it('sendMessage optimistically titles an untitled session (sidebar surfacing)', () => {
    useSessionsStore.setState({
      sessions: [{ id: 'session-1', title: undefined } as Session],
      currentSession: null,
    });
    const { result } = renderHook(() => useWebSocket('session-1'));

    act(() => {
      result.current.sendMessage('Investigate the GitLab 500s');
    });

    expect(useSessionsStore.getState().sessions[0].title).toBe('Investigate the GitLab 500s');
  });

  it('retryMessage clears the error and starts streaming when the frame is sent', () => {
    useChatStore.setState({ messages: [{ ...failedMessage }] });
    const { result } = renderHook(() => useWebSocket('session-1'));

    act(() => {
      result.current.retryMessage('m1');
    });

    const msg = useChatStore.getState().messages[0];
    expect(msg.status).toBe('success');
    expect(msg.is_retryable).toBe(false);
    expect(useChatStore.getState().isStreaming).toBe(true);
  });

  it("'reconnecting' toggles isReconnecting; 'connected' clears it", () => {
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[MockWS.instances.length - 1];

    act(() => ws.emit({ type: 'reconnecting', state: true }));
    expect(useChatStore.getState().isReconnecting).toBe(true);

    // Retries exhausted / terminal close — the banner clears, leaving "Disconnected".
    act(() => ws.emit({ type: 'reconnecting', state: false }));
    expect(useChatStore.getState().isReconnecting).toBe(false);

    // A successful reconnect clears the flag even mid-retry.
    act(() => ws.emit({ type: 'reconnecting', state: true }));
    act(() => ws.emit({ type: 'connected' }));
    expect(useChatStore.getState().isConnected).toBe(true);
    expect(useChatStore.getState().isReconnecting).toBe(false);
  });

  it('flushes the queue as one combined message when the turn ends (done)', () => {
    const sendSpy = vi.spyOn(ChatWebSocket.prototype, 'sendMessage');
    useChatStore.setState({
      messages: [],
      streamingBlocks: [],
      isStreaming: true,
      queuedMessages: [
        { id: 'q1', content: 'check the logs' },
        { id: 'q2', content: 'and the deploys' },
      ],
    });
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[MockWS.instances.length - 1];

    act(() => ws.emit({ type: 'done', metadata: {} }));

    // Combined into one turn (joined by blank line), queue drained, new turn started.
    expect(sendSpy).toHaveBeenCalledWith('check the logs\n\nand the deploys', undefined);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
    expect(useChatStore.getState().isStreaming).toBe(true);
    const messages = useChatStore.getState().messages;
    expect(messages[messages.length - 1].content).toBe('check the logs\n\nand the deploys');

    sendSpy.mockRestore();
  });

  it('flushes the queue and clears the banner even when the turn errors', () => {
    const sendSpy = vi.spyOn(ChatWebSocket.prototype, 'sendMessage');
    useChatStore.setState({
      messages: [],
      streamingBlocks: [],
      isStreaming: true,
      queuedMessages: [{ id: 'q1', content: 'retry the check' }],
    });
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[MockWS.instances.length - 1];

    act(() => ws.emit({ type: 'error', content: 'boom' }));

    expect(sendSpy).toHaveBeenCalledWith('retry the check', undefined);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
    expect(useChatStore.getState().error).toBeNull();
    expect(useChatStore.getState().isStreaming).toBe(true);

    sendSpy.mockRestore();
  });

  it('retryMessage is a no-op when the socket cannot send (dropped frame)', () => {
    // A closed/reconnecting socket drops retry (it is not queued). Faking success
    // would strand the UI in a perpetual streaming state — guard against that.
    const spy = vi.spyOn(ChatWebSocket.prototype, 'sendRetry').mockReturnValue(false);
    useChatStore.setState({ messages: [{ ...failedMessage }], isStreaming: false });
    const { result } = renderHook(() => useWebSocket('session-1'));

    act(() => {
      result.current.retryMessage('m1');
    });

    const msg = useChatStore.getState().messages[0];
    expect(msg.status).toBe('error');
    expect(msg.is_retryable).toBe(true);
    expect(useChatStore.getState().isStreaming).toBe(false);
    spy.mockRestore();
  });

  it('mcp_tool_ask stacks a pending ask; mcp_tool_ask_resolved clears it', async () => {
    const { useMcpStore } = await import('@/store/mcp');
    useMcpStore.setState({ pendingAsks: [] });
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[0];

    act(() =>
      ws.emit({
        type: 'mcp_tool_ask',
        ask_id: 'a1',
        mcp_key: 'notion',
        tool: 'search',
        session_id: 'session-1',
      })
    );
    expect(useMcpStore.getState().pendingAsks).toEqual([
      { askId: 'a1', mcpKey: 'notion', tool: 'search', sessionId: 'session-1' },
    ]);

    // Duplicate frame (reconnect replay) must not double the banner.
    act(() =>
      ws.emit({
        type: 'mcp_tool_ask',
        ask_id: 'a1',
        mcp_key: 'notion',
        tool: 'search',
        session_id: 'session-1',
      })
    );
    expect(useMcpStore.getState().pendingAsks).toHaveLength(1);

    act(() => ws.emit({ type: 'mcp_tool_ask_resolved', ask_id: 'a1', verdict: 'deny' }));
    expect(useMcpStore.getState().pendingAsks).toEqual([]);
  });

  it('mcp_tool_ask from a pre-session_id backend downgrades to an empty sessionId', async () => {
    const { useMcpStore } = await import('@/store/mcp');
    useMcpStore.setState({ pendingAsks: [] });
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[0];
    act(() => ws.emit({ type: 'mcp_tool_ask', ask_id: 'a1', mcp_key: 'notion', tool: 'search' }));
    // '' hides the conversation scope in the decision bar instead of misrouting the write.
    expect(useMcpStore.getState().pendingAsks).toEqual([
      { askId: 'a1', mcpKey: 'notion', tool: 'search', sessionId: '' },
    ]);
  });

  it('mcp_tool_ask without required fields is ignored', async () => {
    const { useMcpStore } = await import('@/store/mcp');
    useMcpStore.setState({ pendingAsks: [] });
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[0];
    act(() => ws.emit({ type: 'mcp_tool_ask', ask_id: 'a1' })); // no key/tool
    expect(useMcpStore.getState().pendingAsks).toEqual([]);
  });

  it('stream_resumed marks the turn resuming; done drops the persisted in-progress copy', () => {
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[0];
    // Reload state: the user turn + its persisted in-progress assistant already in the transcript.
    useChatStore.setState({
      messages: [
        { id: 'u1', session_id: 'session-1', role: 'user', content: 'go', created_at: '2026-01-01T00:00:00Z' },
        {
          id: 'a-partial',
          session_id: 'session-1',
          role: 'assistant',
          content: [{ type: 'text', text: 'partial' }],
          created_at: '2026-01-01T00:00:01Z',
        },
      ],
    });
    act(() => ws.emit({ type: 'stream_resumed' }));
    expect(useChatStore.getState().resumingTurn).toBe(true);
    // Replay fills the buffer, then the turn completes.
    act(() => ws.emit({ type: 'text_delta', content: 'partial and more' }));
    act(() => ws.emit({ type: 'done', metadata: {} }));

    const assistants = useChatStore.getState().messages.filter((m) => m.role === 'assistant');
    expect(assistants).toHaveLength(1); // stale partial dropped, completed turn appended once
    expect(useChatStore.getState().resumingTurn).toBe(false);
  });

  it('clears resumingTurn on disconnect (re-set on reconnect if the turn is still running)', () => {
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[0];
    act(() => ws.emit({ type: 'stream_resumed' }));
    expect(useChatStore.getState().resumingTurn).toBe(true);
    act(() => ws.emit({ type: 'disconnected' }));
    expect(useChatStore.getState().resumingTurn).toBe(false);
  });
});

describe('done-event token accounting', () => {
  it('stamps the live-appended assistant message with the turn token counts', () => {
    useChatStore.setState({
      messages: [],
      streamingBlocks: [{ type: 'text', content: 'answer' }],
      isStreaming: true,
      queuedMessages: [],
    });
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[MockWS.instances.length - 1];

    act(() =>
      ws.emit({
        type: 'done',
        metadata: {
          input_tokens: 10,
          output_tokens: 349,
          cache_read_tokens: 27082,
          cache_write_tokens: 3242,
          context_tokens: 15_400,
        },
      }),
    );

    const messages = useChatStore.getState().messages;
    const last = messages[messages.length - 1];
    expect(last.role).toBe('assistant');
    // The per-bubble token line reads these on the LIVE turn, not only after reload.
    expect(last.input_tokens).toBe(10);
    expect(last.output_tokens).toBe(349);
    expect(last.cache_read_tokens).toBe(27082);
    expect(last.cache_write_tokens).toBe(3242);
    // The gauge reads the last call's prompt, never the cumulative counts above.
    expect(last.context_tokens).toBe(15_400);
  });

  it('stamps the context reading on a stopped partial turn, not on the empty placeholder', () => {
    const cases = [
      { blocks: [{ type: 'text' as const, content: 'partial' }], expected: 52_205 },
      // No row is saved for a contentless stop: the live gauge must agree with a reload.
      { blocks: [], expected: null },
    ];
    for (const { blocks, expected } of cases) {
      const spy = vi.fn();
      useSessionsStore.setState({ updateSessionTokens: spy });
      useChatStore.setState({
        messages: [],
        streamingBlocks: blocks,
        isStreaming: true,
        queuedMessages: [],
      });
      renderHook(() => useWebSocket('session-1'));
      const ws = MockWS.instances[MockWS.instances.length - 1];

      act(() =>
        ws.emit({ type: 'done', metadata: { stopped: true, input_tokens: 8, context_tokens: 52_205 } }),
      );

      const messages = useChatStore.getState().messages;
      expect(messages[messages.length - 1].context_tokens).toBe(expected);
      // The burned tokens still reach the session badge.
      expect(spy).toHaveBeenCalledWith('session-1', 8, 0, undefined, undefined);
    }
  });

  it('stamps no context reading when the done metadata lacks it (older agent image)', () => {
    useChatStore.setState({
      messages: [],
      streamingBlocks: [{ type: 'text', content: 'answer' }],
      isStreaming: true,
      queuedMessages: [],
    });
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[MockWS.instances.length - 1];

    act(() =>
      ws.emit({
        type: 'done',
        metadata: { input_tokens: 10, cache_read_tokens: 27082 },
      }),
    );

    const messages = useChatStore.getState().messages;
    expect(messages[messages.length - 1].context_tokens).toBeNull();
  });

  it('refreshes the session badge on a fully-cached turn (fresh in/out zero)', () => {
    const spy = vi.fn();
    useSessionsStore.setState({ updateSessionTokens: spy });
    useChatStore.setState({
      messages: [],
      streamingBlocks: [],
      isStreaming: true,
      queuedMessages: [],
    });
    renderHook(() => useWebSocket('session-1'));
    const ws = MockWS.instances[MockWS.instances.length - 1];

    act(() =>
      ws.emit({
        type: 'done',
        metadata: { input_tokens: 0, output_tokens: 0, cache_read_tokens: 5000 },
      }),
    );

    expect(spy).toHaveBeenCalledWith('session-1', 0, 0, 5000, undefined);
  });

  it('compactContext marks the turn as streaming when the frame goes out', () => {
    const spy = vi.spyOn(ChatWebSocket.prototype, 'sendCompact').mockReturnValue(true);
    useChatStore.setState({ isStreaming: false });
    const { result } = renderHook(() => useWebSocket('session-1'));

    act(() => {
      result.current.compactContext();
    });

    expect(spy).toHaveBeenCalledTimes(1);
    expect(useChatStore.getState().isStreaming).toBe(true);
    spy.mockRestore();
  });

  it('compactContext is a no-op when the socket cannot send (dropped frame)', () => {
    // Same hazard as retry: faking success would strand the composer in a streaming
    // state with no turn behind it.
    const spy = vi.spyOn(ChatWebSocket.prototype, 'sendCompact').mockReturnValue(false);
    useChatStore.setState({ isStreaming: false });
    const { result } = renderHook(() => useWebSocket('session-1'));

    act(() => {
      result.current.compactContext();
    });

    expect(useChatStore.getState().isStreaming).toBe(false);
    spy.mockRestore();
  });

  it('renders the compaction divider as soon as the boundary is committed', () => {
    useChatStore.setState({ messages: [] });
    renderHook(() => useWebSocket('session-1'));

    act(() => {
      MockWS.instances[MockWS.instances.length - 1].emit({
        type: 'context_compacted',
        metadata: {
          id: 'boundary-1',
          created_at: '2026-08-05T10:00:00Z',
          // The persisted row, shipped verbatim — the client never re-encodes the shape.
          content: {
            type: 'session_event',
            subject: 'context',
            action: 'compacted',
            targets: [{ message_count: 12, trigger: 'manual' }],
          },
        },
      });
    });

    const rows = useChatStore.getState().messages;
    expect(rows).toHaveLength(1);
    expect(rows[0].id).toBe('boundary-1');  // same id as the DB row: no double divider on reload
    expect(rows[0].role).toBe('system');
    expect(rows[0].content).toMatchObject({
      subject: 'context',
      action: 'compacted',
      targets: [{ message_count: 12, trigger: 'manual' }],
    });
  });

  it('renders one divider when the row also arrives from a history fetch', () => {
    // A history load landing between the boundary commit and the terminal `done` would
    // otherwise duplicate the row — and its React key.
    useChatStore.setState({ messages: [] });
    renderHook(() => useWebSocket('session-1'));
    const frame = {
      type: 'context_compacted' as const,
      metadata: {
        id: 'boundary-1',
        created_at: '2026-08-05T10:00:00Z',
        content: { type: 'session_event', subject: 'context', action: 'compacted' },
      },
    };

    act(() => {
      MockWS.instances[MockWS.instances.length - 1].emit(frame);
      MockWS.instances[MockWS.instances.length - 1].emit(frame);
    });

    expect(useChatStore.getState().messages).toHaveLength(1);
  });
});

describe('useWebSocket artifacts', () => {
  const AID = 'a'.repeat(32);
  const files = [{ name: 'report.html', content_type: 'text/html; charset=utf-8', size: 10 }];
  // held: a `done` follows (captured at done); unheld: captured in the finally after an error.
  const artifactsFrame = { type: 'artifacts', metadata: { artifact_id: AID, files, held: true } };
  const unheldFrame = { type: 'artifacts', metadata: { artifact_id: AID, files, held: false } };
  const roles = () => useChatStore.getState().messages.map((m) => m.role);
  const emit = (...frames: unknown[]) =>
    act(() => {
      const ws = MockWS.instances[MockWS.instances.length - 1];
      for (const f of frames) ws.emit(f);
    });
  const cards = () =>
    useChatStore
      .getState()
      .messages.filter((m) => typeof m.content === 'object' && !Array.isArray(m.content) && m.content.subject === 'artifacts');

  beforeEach(() => {
    MockWS.instances.length = 0;
    useChatStore.getState().resetChat();
  });

  it('008-AC3, 008-AC1 (UI half): text_delta -> artifacts -> done puts one card after the assistant reply', () => {
    renderHook(() => useWebSocket('session-1'));
    emit({ type: 'text_delta', content: 'Report written.' }, artifactsFrame);

    // Held: the reply it belongs to does not exist yet.
    expect(cards()).toHaveLength(0);

    emit({ type: 'done', metadata: {} });

    const rows = useChatStore.getState().messages;
    expect(rows.map((m) => m.role)).toEqual(['assistant', 'system']);
    expect(rows[1].session_id).toBe('session-1');
    expect(rows[1].content).toEqual({
      type: 'session_event',
      subject: 'artifacts',
      action: 'created',
      artifact_id: AID,
      files,
    });
    expect(useChatStore.getState().pendingArtifacts).toHaveLength(0);
  });

  it('008-AC3: a tool-only turn seen by a peer (no isStreaming) still holds the card until done', () => {
    renderHook(() => useWebSocket('session-1'));
    emit(
      { type: 'tool_start', tool_name: 'bash', tool_input: {} },
      { type: 'tool_result', tool_name: 'bash', content: 'ok' },
      artifactsFrame,
      { type: 'done', metadata: {} },
    );
    expect(useChatStore.getState().messages.map((m) => m.role)).toEqual(['assistant', 'system']);
  });

  it('008-AC12/AC3: error -> artifacts(held:false) adds the card at once', () => {
    renderHook(() => useWebSocket('session-1'));
    emit({ type: 'text_delta', content: 'partial' }, { type: 'error', content: 'boom' }, unheldFrame);
    expect(cards()).toHaveLength(1);
    expect(useChatStore.getState().pendingArtifacts).toHaveLength(0);
  });

  it('error -> artifacts(held:false) adds the card at once even when a queued message opened the next turn', () => {
    useChatStore.getState().enqueueMessage('next question');
    renderHook(() => useWebSocket('session-1'));
    emit({ type: 'text_delta', content: 'partial' }, { type: 'error', content: 'boom' });
    expect(useChatStore.getState().isStreaming).toBe(true); // the flushed queue started a turn

    emit(unheldFrame);

    expect(roles()).toEqual(['user', 'system']);
  });

  it('008-AC3: CLI error -> artifacts(held:true) -> done puts the card under the reply', () => {
    renderHook(() => useWebSocket('session-1'));
    emit(
      { type: 'stream_resumed' },
      { type: 'text_delta', content: 'partial' },
      { type: 'error', content: 'stream broke' },
      artifactsFrame,
      { type: 'done', metadata: {} },
    );
    expect(roles()).toEqual(['assistant', 'system']);
  });

  it('008-AC3: a "busy" error mid-turn does not release a held card early', () => {
    renderHook(() => useWebSocket('session-1'));
    emit(
      { type: 'text_delta', content: 'report' },
      // A second tab's rejected send, while this turn runs.
      { type: 'error', content: 'A response is already in progress' },
      artifactsFrame,
      { type: 'done', metadata: {} },
    );
    expect(roles()).toEqual(['assistant', 'system']);
  });

  it('a held card of a turn that ended while disconnected does not land under the next turn', () => {
    renderHook(() => useWebSocket('session-1'));
    emit(
      { type: 'stream_resumed' },
      { type: 'text_delta', content: 'A' },
      artifactsFrame,
      { type: 'disconnected' },
      { type: 'connected' },
      // Turn A finished during the outage; turn B opens on this socket.
      { type: 'stream_resumed' },
      { type: 'text_delta', content: 'B' },
      { type: 'done', metadata: {} },
    );
    expect(roles()).toEqual(['assistant']);
    expect(useChatStore.getState().pendingArtifacts).toHaveLength(0);
  });

  it('a resumed turn replaying its artifacts event yields one card', () => {
    renderHook(() => useWebSocket('session-1'));
    emit({ type: 'text_delta', content: 'a' }, artifactsFrame);
    // Reconnect into the still-running turn: the server replays its buffer.
    emit({ type: 'stream_resumed' }, { type: 'text_delta', content: 'a' }, artifactsFrame, artifactsFrame);
    emit({ type: 'done', metadata: {} });
    expect(cards()).toHaveLength(1);
  });

  it('008-AC2: a history reload carrying the row does not duplicate the live card', () => {
    renderHook(() => useWebSocket('session-1'));
    emit({ type: 'text_delta', content: 'done' }, artifactsFrame, { type: 'done', metadata: {} });
    const historyRow: Message = {
      id: 'db-row-1',
      session_id: 'session-1',
      role: 'system',
      content: { type: 'session_event', subject: 'artifacts', action: 'created', artifact_id: AID, files },
      created_at: '2026-12-10T10:00:01Z',
    };

    act(() => {
      useChatStore.getState().applyServerMessages([
        { id: 'db-a', session_id: 'session-1', role: 'assistant', content: 'done', created_at: '2026-12-10T10:00:00Z' },
        historyRow,
      ]);
    });
    expect(cards().map((m) => m.id)).toEqual(['db-row-1']);

    // A replayed live event after the reload is skipped against the history row.
    emit(artifactsFrame, { type: 'done', metadata: {} });
    expect(cards()).toHaveLength(1);
  });

  it('a held card whose history row loaded meanwhile is not added again at done', () => {
    renderHook(() => useWebSocket('session-1'));
    emit({ type: 'text_delta', content: 'x' }, artifactsFrame);
    // The previous turn's done was missed (socket drop); a history fetch brings the row.
    act(() => {
      useChatStore.setState({
        messages: [
          {
            id: 'db-row-1',
            session_id: 'session-1',
            role: 'system',
            content: { type: 'session_event', subject: 'artifacts', action: 'created', artifact_id: AID, files },
            created_at: '2026-12-10T10:00:01Z',
          },
        ],
      });
    });

    emit({ type: 'text_delta', content: 'y' }, { type: 'done', metadata: {} });

    expect(cards().map((m) => m.id)).toEqual(['db-row-1']);
  });
});
