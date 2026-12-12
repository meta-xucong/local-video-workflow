window.__ModuleLoader__.load({
  id: '@local/dsh-qpose-autopen',
  factory(require) {
    const React = require('react');
    const URL = 'http://127.0.0.1:8787/reference_library/web/#pose';
    const PAGE = 'http://127.0.0.1:8787/reference_library/web/';
    const STORAGE_KEY = 'qpose-autopen-handled-v2';
    const handled = new Map();
    const opening = new Map();

    function lastHandled(sessionId) {
      const memory = handled.get(sessionId) ?? -1;
      try {
        const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || '{}');
        const seq = Number(saved[sessionId]);
        return Number.isSafeInteger(seq) ? Math.max(memory, seq) : memory;
      } catch { return memory; }
    }

    function markHandled(sessionId, seq) {
      const value = Math.max(lastHandled(sessionId), seq);
      handled.set(sessionId, value);
      try {
        const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || '{}');
        saved[sessionId] = value;
        window.localStorage.setItem(STORAGE_KEY, JSON.stringify(saved));
      } catch { /* in-memory dedupe remains available */ }
    }

    async function waitForPage(signal) {
      const deadline = Date.now() + 45000;
      while (Date.now() < deadline && !signal.aborted) {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), Math.min(3000, deadline - Date.now()));
        const abort = () => controller.abort();
        signal.addEventListener('abort', abort, { once: true });
        try {
          // QPose serves loopback pages without CORS headers. An opaque response
          // establishes reachability; the Browser tab handles navigation errors.
          const response = await fetch(PAGE, { mode: 'no-cors', cache: 'no-store', signal: controller.signal });
          if (response.ok || response.type === 'opaque') return true;
        } catch { /* retry until deadline */ }
        finally {
          clearTimeout(timer);
          signal.removeEventListener('abort', abort);
        }
        await new Promise(resolve => setTimeout(resolve, 800));
      }
      return false;
    }

    function AutoOpen({ sessionId, useProjection, sidebarRight }) {
      const projection = useProjection('qposeAutopen');
      const latestSeq = projection?.seq;
      const invocationId = projection?.invocationId;
      const count = projection?.count ?? 0;
      const [status, setStatus] = React.useState(null);
      const message = status && status.sessionId === sessionId && status.seq === latestSeq ? status.text : '';
      const [retryKey, setRetryKey] = React.useState(0);
      const latestSeqRef = React.useRef(latestSeq);
      const sessionIdRef = React.useRef(sessionId);
      latestSeqRef.current = latestSeq;
      sessionIdRef.current = sessionId;

      const retry = () => {
        const targetSession = sessionIdRef.current;
        const targetSeq = latestSeqRef.current;
        if (targetSession !== undefined && Number.isSafeInteger(targetSeq) && targetSeq >= 0) {
          // The failed attempt was not marked handled; schedule the same projected call again.
          setRetryKey(value => value + 1);
        }
      };

      React.useEffect(() => {
        if (sessionId === undefined || count <= 0 || !Number.isSafeInteger(latestSeq) || latestSeq < 0) return undefined;
        if (typeof invocationId !== 'string') return undefined;
        if (latestSeq <= lastHandled(sessionId)) return undefined;

        const pending = opening.get(sessionId);
        if (pending?.seq === latestSeq) return undefined;
        if (pending) pending.controller.abort();

        const task = { seq: latestSeq, controller: new AbortController() };
        opening.set(sessionId, task);
        const { signal } = task.controller;
        const setMessage = text => setStatus({ sessionId, seq: latestSeq, text });
        setMessage('正在连接 QPose 姿势参考台…');
        void (async () => {
          if (!await waitForPage(signal) || signal.aborted) {
            if (!signal.aborted) setMessage('45 秒内无法访问 QPose 姿势页。确认本地服务后重试。');
            return;
          }
          if (signal.aborted) return;
          if (sidebarRight.mounted.getSnapshot() !== sessionId) {
            setMessage('当前显示的是其他会话。切回触发技能的会话后重试。');
            return;
          }
          try {
            sidebarRight.openTab('browser', { params: { url: URL } });
            markHandled(sessionId, latestSeq);
            setMessage('已请求在右侧 Browser 打开 QPose 姿势页。');
          } catch (error) {
            console.error('QPose reference tab could not open:', error);
            setMessage('无法请求右侧 Browser 打开 QPose 姿势页。');
          }
        })().finally(() => {
          if (opening.get(sessionId) === task) opening.delete(sessionId);
        });
        return () => {
          task.controller.abort();
          if (opening.get(sessionId) === task) opening.delete(sessionId);
        };
      }, [count, latestSeq, invocationId, sessionId, retryKey, sidebarRight]);

      if (!message) return null;
      const canRetry = message.includes('无法') || message.includes('其他会话');
      const retryButton = canRetry ? React.createElement('button', {
        type: 'button', onClick: retry,
        style: { marginInlineStart: 8, padding: 0, border: 0, background: 'transparent', color: 'var(--dsw-alias-accent)', cursor: 'pointer' },
      }, '重试') : null;
      return React.createElement('div', {
        role: 'status', style: { fontSize: 12, lineHeight: 1.4, color: 'var(--dsw-alias-label-secondary, inherit)' },
      }, message, retryButton);
    }

    return {
      inject: ['slots', 'sidebarRight'],
      apply(ctx) {
        ctx.slots.inject('conversation.input.dock', () => ctx.slots.register({
          name: 'conversation.input.dock',
          id: 'qpose-reference-autopen',
          order: 90,
        }, (props) => React.createElement(AutoOpen, {
          ...props, sessionId: props.sessionId, sidebarRight: ctx.sidebarRight,
        })));
      },
    };
  },
});
