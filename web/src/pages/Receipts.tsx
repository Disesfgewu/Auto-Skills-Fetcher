import { useEffect, useRef, useState } from 'react';
import { api, errorMessage, type FeatureStatus, type ProjectReceipts, type ReceiptEntry } from '../api';
import { AcBadge, AC_STATE_LABEL, Badge, Empty, ErrorBox, Modal, shortHash, Spinner, useLoad, type Tone } from '../components';

function pct(score: number | null): number | null {
  if (score === null || score === undefined) return null;
  return score <= 1 ? Math.round(score * 100) : Math.round(score);
}

const REVIEW: Record<string, { label: string; tone: Tone }> = {
  pass: { label: 'Codex 審查通過', tone: 'ok' },
  blocked: { label: 'Codex 審查擋下', tone: 'bad' },
  missing: { label: '缺少 Codex 審查', tone: 'warn' },
};

function str(v: unknown): string | null {
  if (v === null || v === undefined || v === '') return null;
  return typeof v === 'string' ? v : JSON.stringify(v);
}

/** Pull test / claim / log for an AC out of the open-shaped receipt entries. */
function acEvidence(entries: ReceiptEntry[], ac: string) {
  const mine = entries.filter((e) => e.ac_id === ac || (Array.isArray(e.ac_ids) && (e.ac_ids as unknown[]).includes(ac)));
  const last = mine[mine.length - 1];
  if (!last) return null;
  const claim = last.claim as Record<string, unknown> | undefined;
  return {
    test: str(last.test ?? last.test_id ?? claim?.test),
    claim: str(claim ? (claim.how_to_reproduce ?? claim) : (last.how_to_reproduce ?? last.claim)),
    claimKind: str(claim?.kind ?? last.claim_kind),
    expected: str(claim?.expected ?? last.expected),
    log: str(last.log ?? last.log_path),
    count: mine.length,
  };
}

interface ReviewItem {
  severity?: string;
  file?: string;
  line?: number;
  reason?: string;
  ac_id?: string;
}

function reviewItems(entries: ReceiptEntry[]): ReviewItem[] {
  const reviews = entries.filter((e) => e.kind === 'review' || e.type === 'review');
  const last = reviews[reviews.length - 1];
  const items = (last?.items ?? last?.findings ?? []) as ReviewItem[];
  return Array.isArray(items) ? items : [];
}

function LogModal({ project, path, onClose }: { project: string; path: string; onClose: () => void }) {
  const log = useLoad(() => api.log(project, path), [project, path]);
  const text = log.data === null ? '' : typeof log.data === 'string' ? log.data : JSON.stringify(log.data, null, 2);
  return (
    <Modal title={`Log：${path}`} onClose={onClose} wide>
      {log.loading && <Spinner />}
      {log.error && <ErrorBox message={log.error} onRetry={log.reload} />}
      {!log.loading && !log.error && <pre className="code">{text || '（空白）'}</pre>}
    </Modal>
  );
}

function FeatureRow({ project, f, defaultOpen, onRechecked }: { project: string; f: FeatureStatus; defaultOpen: boolean; onRechecked: () => void }) {
  const [open, setOpen] = useState(defaultOpen);
  const [showBlocking, setShowBlocking] = useState(false);
  const [log, setLog] = useState<string | null>(null);
  const [recheck, setRecheck] = useState<{ busy: boolean; result?: unknown; error?: string } | null>(null);
  const detail = useLoad(() => (open ? api.receipt(project, f.feature) : Promise.resolve(null)), [open, project, f.feature]);
  const status = detail.data?.status ?? f;
  const acs = Object.entries(status.acs ?? {});
  const passCount = acs.filter(([, s]) => s === 'pass').length;
  const ms = pct(status.mutation_score);
  const review = REVIEW[status.review] ?? { label: `審查：${status.review}`, tone: 'neutral' as Tone };
  const entries = detail.data?.entries ?? [];
  const items = reviewItems(entries);
  const blocking = items.filter((i) => i.severity === 'blocking');

  const doRecheck = async (sample: boolean) => {
    setRecheck({ busy: true });
    try {
      const result = await api.recheck(project, f.feature, sample);
      setRecheck({ busy: false, result });
      detail.reload();
      onRechecked();
    } catch (e) {
      setRecheck({ busy: false, error: errorMessage(e) });
    }
  };

  return (
    <li className={`feature ${status.green ? 'is-green' : 'is-red'}`}>
      <button className="feature-head" onClick={() => setOpen(!open)} aria-expanded={open}>
        <span className="feature-icon" aria-hidden>
          {status.green ? '✅' : '❌'}
        </span>
        <span className="feature-name">{status.feature}</span>
        <span className="feature-summary">
          {status.green ? '已驗證' : `${status.gaps.length || acs.length - passCount} 個缺口`}・AC {passCount}/{acs.length} 通過
          {ms !== null ? `・突變分數 ${ms}%` : '・突變分數 —'}
        </span>
        <Badge tone={review.tone}>{review.label}</Badge>
        <span className="chev" aria-hidden>
          {open ? '▾' : '▸'}
        </span>
      </button>
      {open && (
        <div className="feature-body stack">
          <dl className="kv kv-inline">
            <dt>樹雜湊</dt>
            <dd>
              <code>{shortHash(status.tree_hash, 16)}</code>
            </dd>
            <dt>突變分數</dt>
            <dd>
              {ms === null ? (
                <span className="muted">尚無（或語言不支援突變測試）</span>
              ) : (
                <span className={ms >= 80 ? 'ok-text' : 'bad-text'}>
                  {ms}%{ms < 80 ? '（未達 80% 門檻）' : ''}
                </span>
              )}
            </dd>
          </dl>

          {status.gaps.length > 0 && (
            <div className="callout callout-error">
              <div>
                <strong>缺口</strong>
                <ul className="tight">
                  {status.gaps.map((g, i) => (
                    <li key={i}>{typeof g === 'string' ? g : JSON.stringify(g)}</li>
                  ))}
                </ul>
              </div>
            </div>
          )}

          {detail.loading && <Spinner label="讀取收據…" />}
          {detail.error && <ErrorBox message={detail.error} onRetry={detail.reload} />}

          {acs.length === 0 ? (
            <p className="muted">規格中沒有 AC。</p>
          ) : (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>AC</th>
                    <th>狀態</th>
                    <th>測試 / 主張</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {acs.map(([id, state]) => {
                    const ev = acEvidence(entries, id);
                    return (
                      <tr key={id}>
                        <td className="mono nowrap">{id}</td>
                        <td>
                          <AcBadge state={state} />
                        </td>
                        <td>
                          {ev ? (
                            <>
                              {ev.test && <div className="mono small">{ev.test}</div>}
                              {ev.claim && ev.claim !== ev.test && (
                                <div className="cell-sub">
                                  {ev.claimKind && <Badge>{ev.claimKind}</Badge>} <span className="mono">{ev.claim}</span>
                                  {ev.expected && <> → 預期 {ev.expected}</>}
                                </div>
                              )}
                            </>
                          ) : (
                            <span className="muted small">{detail.loading ? '…' : AC_STATE_LABEL[state as keyof typeof AC_STATE_LABEL]?.help ?? '無紀錄'}</span>
                          )}
                        </td>
                        <td className="num">
                          {ev?.log ? (
                            <button className="link-btn" onClick={() => setLog(ev.log)}>
                              看 log
                            </button>
                          ) : (
                            <span className="muted small">無 log</span>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          <div className="review-box">
            <div className="row between wrap">
              <Badge tone={review.tone}>{review.label}</Badge>
              {blocking.length > 0 && (
                <button className="link-btn" onClick={() => setShowBlocking(!showBlocking)} aria-expanded={showBlocking}>
                  {showBlocking ? '收合' : `展開 ${blocking.length} 個 blocking 項目`}
                </button>
              )}
            </div>
            {status.review === 'missing' && <p className="small muted">Codex 不可用或尚未送審。缺少審查不算綠，不會自動略過。</p>}
            {showBlocking && (
              <ul className="findings">
                {blocking.map((b, i) => (
                  <li key={i}>
                    <Badge tone="bad">blocking</Badge>{' '}
                    {b.file && (
                      <code>
                        {b.file}
                        {b.line ? `:${b.line}` : ''}
                      </code>
                    )}{' '}
                    {b.ac_id && <span className="muted small">{b.ac_id}</span>}
                    <div>{b.reason}</div>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="row wrap gap-sm">
            <button className="btn" onClick={() => doRecheck(true)} disabled={recheck?.busy}>
              重新驗證（抽查）
            </button>
            <button className="btn" onClick={() => doRecheck(false)} disabled={recheck?.busy}>
              重新驗證（全部）
            </button>
            {recheck?.busy && <Spinner label="在乾淨環境重跑中…" />}
          </div>
          {recheck?.error && <ErrorBox message={recheck.error} />}
          {recheck?.result !== undefined && <pre className="code code-sm">{JSON.stringify(recheck.result, null, 2)}</pre>}
          <p className="muted small">收據只能由驗證器寫入；這裡不提供修改收據或核准測試修改的功能（核准只能在 PR 上加 label）。</p>
        </div>
      )}
      {log && <LogModal project={project} path={log} onClose={() => setLog(null)} />}
    </li>
  );
}

function ProjectCard({ p, focused, onRechecked }: { p: ProjectReceipts; focused: boolean; onRechecked: () => void }) {
  const ref = useRef<HTMLElement>(null);
  useEffect(() => {
    if (focused) ref.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }, [focused]);
  const red = p.features.filter((f) => !f.green).length;
  return (
    <section ref={ref} className={`card project ${focused ? 'is-focused' : ''}`}>
      <header className="row between wrap">
        <div>
          <h3 className="m0">{p.project}</h3>
          <div className="cell-sub mono">{p.path}</div>
        </div>
        {!p.exists ? (
          <Badge tone="warn">找不到</Badge>
        ) : p.features.length === 0 ? (
          <Badge>尚無 feature</Badge>
        ) : red === 0 ? (
          <Badge tone="ok">全綠 {p.features.length}</Badge>
        ) : (
          <Badge tone="bad">缺口 {red}</Badge>
        )}
      </header>
      {!p.exists ? (
        <p className="muted small">登錄的專案資料夾已不存在（可能被移動或刪除）。其他專案不受影響。</p>
      ) : p.features.length === 0 ? (
        <p className="muted small">
          這個專案還沒有任何收據。在專案中撰寫 <code>specs/&lt;feature&gt;.md</code> 並走一次紅→綠燈後會出現在這裡。
        </p>
      ) : (
        <ul className="features">
          {p.features.map((f) => (
            <FeatureRow key={f.feature} project={p.project} f={f} defaultOpen={focused && !f.green} onRechecked={onRechecked} />
          ))}
        </ul>
      )}
    </section>
  );
}

export default function Receipts({ focusProject, onChanged }: { focusProject: string; onChanged: () => void }) {
  const data = useLoad(() => api.receipts(), []);
  const reload = () => {
    data.reload();
    onChanged();
  };
  if (data.loading && !data.data) return <Spinner />;
  if (data.error && !data.data) return <ErrorBox message={data.error} onRetry={data.reload} />;
  if (!data.data || data.data.length === 0)
    return (
      <Empty title="還沒有登錄任何專案">
        <p>
          在專案資料夾執行 <code>skillpack verify init</code>，專案會寫入 <code>~/.skillpack/projects.json</code> 並出現在這裡。
        </p>
      </Empty>
    );
  return (
    <div className="stack">
      <div className="legend">
        {Object.keys(AC_STATE_LABEL).map((k) => (
          <AcBadge key={k} state={k} />
        ))}
      </div>
      {data.data.map((p) => (
        <ProjectCard key={p.project} p={p} focused={p.project === focusProject} onRechecked={reload} />
      ))}
    </div>
  );
}
