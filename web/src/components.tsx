import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { ApiError, errorMessage, type AcState, type PlanResult } from './api';

// ---------- Data loading ----------

export interface Loadable<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  reload: () => void;
}

export function useLoad<T>(fn: () => Promise<T>, deps: unknown[] = []): Loadable<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let alive = true;
    setLoading(true);
    fn()
      .then((d) => {
        if (!alive) return;
        setData(d);
        setError(null);
      })
      .catch((e) => alive && setError(errorMessage(e)))
      .finally(() => alive && setLoading(false));
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, tick]);
  const reload = useCallback(() => setTick((t) => t + 1), []);
  return { data, error, loading, reload };
}

// ---------- Small pieces ----------

export function Spinner({ label = '載入中…' }: { label?: string }) {
  return (
    <div className="spinner" role="status">
      <span className="spinner-dot" aria-hidden />
      {label}
    </div>
  );
}

export function ErrorBox({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="callout callout-error" role="alert">
      <span>{message}</span>
      {onRetry && (
        <button className="btn btn-sm" onClick={onRetry}>
          重試
        </button>
      )}
    </div>
  );
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="empty">
      <div className="empty-title">{title}</div>
      {children && <div className="empty-body">{children}</div>}
    </div>
  );
}

export function Badge({ tone = 'neutral', children, title }: { tone?: Tone; children: ReactNode; title?: string }) {
  return (
    <span className={`badge badge-${tone}`} title={title}>
      {children}
    </span>
  );
}

export type Tone = 'ok' | 'bad' | 'warn' | 'info' | 'neutral';

export const AC_STATE_LABEL: Record<AcState, { label: string; tone: Tone; help: string }> = {
  pass: { label: '通過', tone: 'ok', help: '系統在乾淨環境重現成功' },
  fail: { label: '失敗', tone: 'bad', help: '測試執行失敗' },
  'no-test': { label: '無測試', tone: 'warn', help: '這條 AC 沒有對應的測試' },
  'no-red': { label: '無紅燈', tone: 'warn', help: '缺少紅燈紀錄，無法證明測試先失敗過' },
  tampered: { label: '遭竄改', tone: 'bad', help: '重新驗證的結果與收據不符' },
  'review-blocked': { label: '審查擋下', tone: 'bad', help: 'Codex 審查有未解決的 blocking 項目' },
};

export function AcBadge({ state }: { state: string }) {
  const m = AC_STATE_LABEL[state as AcState] ?? { label: state, tone: 'neutral' as Tone, help: '未知狀態' };
  return (
    <span className={`light light-${m.tone}`} title={m.help}>
      <span className="light-dot" aria-hidden />
      {m.label}
    </span>
  );
}

export function shortHash(h: string | null | undefined, n = 10): string {
  if (!h) return '—';
  const v = h.includes(':') ? h.split(':')[1] : h;
  return v.slice(0, n);
}

export function fmtNum(n: number | null | undefined): string {
  return n === null || n === undefined ? '—' : n.toLocaleString('zh-TW');
}

// ---------- Overlays ----------

export function Modal({
  title,
  onClose,
  children,
  footer,
  wide,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  wide?: boolean;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose();
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);
  return createPortal(
    <div className="overlay" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className={`modal${wide ? ' modal-wide' : ''}`} role="dialog" aria-modal="true" aria-label={title}>
        <header className="modal-head">
          <h2>{title}</h2>
          <button className="icon-btn" onClick={onClose} aria-label="關閉">
            ✕
          </button>
        </header>
        <div className="modal-body">{children}</div>
        {footer && <footer className="modal-foot">{footer}</footer>}
      </div>
    </div>,
    document.body,
  );
}

export function Drawer({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose();
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);
  return createPortal(
    <div className="overlay overlay-drawer" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <aside className="drawer" role="dialog" aria-modal="true" aria-label={title}>
        <header className="modal-head">
          <h2>{title}</h2>
          <button className="icon-btn" onClick={onClose} aria-label="關閉">
            ✕
          </button>
        </header>
        <div className="drawer-body">{children}</div>
      </aside>
    </div>,
    document.body,
  );
}

// ---------- Diff rendering ----------

function DiffText({ text }: { text: string }) {
  if (!text.trim()) return <p className="muted">沒有任何變更。</p>;
  return (
    <pre className="diff">
      {text.split('\n').map((line, i) => {
        const cls =
          line.startsWith('+++') || line.startsWith('---')
            ? 'd-file'
            : line.startsWith('@@')
              ? 'd-hunk'
              : line.startsWith('+')
                ? 'd-add'
                : line.startsWith('-')
                  ? 'd-del'
                  : '';
        return (
          <span key={i} className={`d-line ${cls}`}>
            {line || ' '}
            {'\n'}
          </span>
        );
      })}
    </pre>
  );
}

/** Renders a unified diff string, a map of {label: diff}, a list of diffs, or arbitrary JSON. */
export function DiffView({ diff }: { diff: unknown }) {
  if (diff === null || diff === undefined) return <p className="muted">伺服器沒有回傳 diff。</p>;
  if (typeof diff === 'string') return <DiffText text={diff} />;
  if (Array.isArray(diff)) {
    if (diff.length === 0) return <p className="muted">沒有任何變更。</p>;
    return (
      <div className="diff-group">
        {diff.map((d, i) => {
          const obj = d && typeof d === 'object' ? (d as Record<string, unknown>) : null;
          const label = obj ? String(obj.agent ?? obj.path ?? obj.file ?? obj.name ?? `#${i + 1}`) : `#${i + 1}`;
          const body = obj ? (obj.diff ?? obj.text ?? obj.patch ?? obj) : d;
          return (
            <section key={i}>
              <h4 className="diff-label">{label}</h4>
              <DiffView diff={body} />
            </section>
          );
        })}
      </div>
    );
  }
  if (typeof diff === 'object') {
    const entries = Object.entries(diff as Record<string, unknown>);
    const allText = entries.every(([, v]) => typeof v === 'string' || (v && typeof v === 'object'));
    if (allText && entries.length > 0) {
      return (
        <div className="diff-group">
          {entries.map(([k, v]) => (
            <section key={k}>
              <h4 className="diff-label">{k}</h4>
              <DiffView diff={v} />
            </section>
          ))}
        </div>
      );
    }
  }
  return <pre className="code">{JSON.stringify(diff, null, 2)}</pre>;
}

// ---------- plan → diff → apply flow ----------

type FlowState =
  | { phase: 'idle' }
  | { phase: 'planning'; title: string }
  | { phase: 'review'; title: string; plan: PlanResult; apply: (id: string) => Promise<unknown> }
  | { phase: 'applying'; title: string; plan: PlanResult; apply: (id: string) => Promise<unknown> }
  | { phase: 'error'; title: string; message: string; conflict: boolean; plan?: PlanResult; apply?: (id: string) => Promise<unknown> };

/**
 * Every mutating action goes through: plan (server computes diff) → user reviews diff → apply(plan_id).
 * 409 on either step shows a reload prompt instead of retrying silently.
 */
export function usePlanFlow(onApplied: () => void) {
  const [state, setState] = useState<FlowState>({ phase: 'idle' });

  const start = useCallback(
    async (title: string, plan: () => Promise<PlanResult>, apply: (planId: string) => Promise<unknown>) => {
      setState({ phase: 'planning', title });
      try {
        const p = await plan();
        setState({ phase: 'review', title, plan: p, apply });
      } catch (e) {
        setState({ phase: 'error', title, message: errorMessage(e), conflict: e instanceof ApiError && e.status === 409 });
      }
    },
    [],
  );

  const close = useCallback(() => setState({ phase: 'idle' }), []);

  const confirm = useCallback(async () => {
    if (state.phase !== 'review') return;
    const { title, plan, apply } = state;
    setState({ phase: 'applying', title, plan, apply });
    try {
      await apply(plan.plan_id);
      setState({ phase: 'idle' });
      onApplied();
    } catch (e) {
      setState({ phase: 'error', title, message: errorMessage(e), conflict: e instanceof ApiError && e.status === 409, plan, apply });
    }
  }, [state, onApplied]);

  let modal: ReactNode = null;
  if (state.phase !== 'idle') {
    const busy = state.phase === 'planning' || state.phase === 'applying';
    const plan = 'plan' in state ? state.plan : undefined;
    modal = (
      <Modal
        title={state.title}
        onClose={busy ? () => undefined : close}
        wide
        footer={
          state.phase === 'error' && state.conflict ? (
            <>
              <button className="btn" onClick={close}>
                取消
              </button>
              <button className="btn btn-primary" onClick={() => window.location.reload()}>
                重新載入頁面
              </button>
            </>
          ) : (
            <>
              <button className="btn" onClick={close} disabled={busy}>
                取消
              </button>
              <button className="btn btn-primary" onClick={confirm} disabled={state.phase !== 'review'}>
                {state.phase === 'applying' ? '套用中…' : '確認套用'}
              </button>
            </>
          )
        }
      >
        {state.phase === 'planning' && <Spinner label="正在產生變更預覽…" />}
        {state.phase === 'error' && (
          <div className={`callout ${state.conflict ? 'callout-warn' : 'callout-error'}`} role="alert">
            {state.conflict ? (
              <span>
                <strong>資料已被其他分頁或程序修改。</strong>為避免覆蓋別人的變更，這次沒有寫入。請重新載入頁面，確認最新內容後再操作一次。
              </span>
            ) : (
              <span>{state.message}</span>
            )}
          </div>
        )}
        {plan && (
          <>
            <p className="muted small" hidden={state.phase === 'error'}>
              以下是套用後會發生的變更（plan <code>{plan.plan_id}</code>）。確認無誤再按「確認套用」。
            </p>
            <DiffView diff={plan.diffs ?? plan.diff} />
          </>
        )}
      </Modal>
    );
  }
  return { start, modal, busy: state.phase !== 'idle' };
}
