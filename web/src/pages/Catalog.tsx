import { useEffect, useMemo, useRef, useState } from 'react';
import { api, errorMessage, type CatalogItem, type CatalogQuery, type JobStatus } from '../api';
import { Badge, Drawer, Empty, ErrorBox, fmtNum, shortHash, Spinner, useLoad } from '../components';

const SCORE_LABEL: Record<string, string> = {
  popularity: '熱門度',
  freshness: '新鮮度',
  structure: '結構',
  domain: '領域契合',
  trust: '信任度',
  total: '總分',
};

function useDebounced<T>(value: T, ms = 250): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}

function JobPanel({ kind, onDone }: { kind: 'sync' | 'discover'; onDone: () => void }) {
  const [status, setStatus] = useState<JobStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const doneRef = useRef(onDone);
  doneRef.current = onDone;
  useEffect(() => {
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;
    (async () => {
      try {
        const { job_id } = kind === 'sync' ? await api.sync() : await api.discover();
        const poll = async () => {
          if (!alive) return;
          try {
            const s = await api.job(job_id);
            if (!alive) return;
            setStatus(s);
            if (s.status === 'done' || s.status === 'failed') {
              if (s.status === 'done') doneRef.current();
              return;
            }
            timer = setTimeout(poll, 1000);
          } catch (e) {
            if (alive) setError(errorMessage(e));
          }
        };
        poll();
      } catch (e) {
        if (alive) setError(errorMessage(e));
      }
    })();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [kind]);
  const log = status ? (Array.isArray(status.log_tail) ? status.log_tail.join('\n') : status.log_tail) : '';
  const label = kind === 'sync' ? '同步' : '探索新來源';
  return (
    <div className="card job">
      <div className="row between">
        <strong>
          {label}
          {status?.status === 'done' && '：完成'}
          {status?.status === 'failed' && '：失敗'}
        </strong>
        {(!status || status.status === 'running' || status.status === 'queued') && !error && <Spinner label="執行中…" />}
      </div>
      {error && <ErrorBox message={error} />}
      {log && <pre className="code code-sm">{log}</pre>}
    </div>
  );
}

function SkillDrawer({ item, onClose }: { item: CatalogItem; onClose: () => void }) {
  const detail = useLoad(() => api.skill(item.skill_id), [item.skill_id]);
  const d = detail.data;
  return (
    <Drawer title={item.name} onClose={onClose}>
      <p>{item.description}</p>
      <dl className="kv">
        <dt>來源</dt>
        <dd>
          <a href={item.url} target="_blank" rel="noreferrer">
            {item.repo}
          </a>
        </dd>
        <dt>領域</dt>
        <dd>{item.domain || '—'}</dd>
        <dt>樹雜湊</dt>
        <dd>
          <code>{shortHash(item.tree_hash, 16)}</code>
        </dd>
        <dt>預估 token</dt>
        <dd>{fmtNum(item.estimated_tokens)}</dd>
      </dl>
      {Object.keys(item.scores ?? {}).length > 0 && (
        <>
          <h3>評分</h3>
          <div className="scores">
            {Object.entries(item.scores).map(([k, v]) => (
              <div key={k} className="score-row">
                <span>{SCORE_LABEL[k] ?? k}</span>
                <span className="bar" aria-hidden>
                  <span style={{ width: `${Math.max(0, Math.min(100, v))}%` }} />
                </span>
                <span className="num">{v.toFixed(0)}</span>
              </div>
            ))}
          </div>
        </>
      )}
      {detail.loading && <Spinner />}
      {detail.error && <ErrorBox message={detail.error} onRetry={detail.reload} />}
      {d && (
        <>
          <h3>安全掃描</h3>
          {d.security_findings.length === 0 ? (
            <div className="callout callout-ok">未發現安全問題。</div>
          ) : (
            <ul className="findings">
              {d.security_findings.map((f, i) => (
                <li key={i}>
                  <Badge tone={f.severity === 'medium' ? 'warn' : 'bad'}>{f.severity}</Badge> <code>{f.rule_id}</code> {f.description}
                  <pre className="code code-sm">{f.evidence}</pre>
                </li>
              ))}
            </ul>
          )}
          {d.files.length > 0 && (
            <>
              <h3>檔案（{d.files.length}）</h3>
              <ul className="file-list">
                {d.files.map((f) => (
                  <li key={f}>
                    <code>{f}</code>
                  </li>
                ))}
              </ul>
            </>
          )}
          <h3>SKILL.md 原文</h3>
          <pre className="code">{d.raw_content}</pre>
        </>
      )}
    </Drawer>
  );
}

export default function Catalog() {
  const [q, setQ] = useState('');
  const [domain, setDomain] = useState('');
  const [minScore, setMinScore] = useState('');
  const [security, setSecurity] = useState<CatalogQuery['security']>('');
  const [job, setJob] = useState<{ kind: 'sync' | 'discover'; n: number } | null>(null);
  const [open, setOpen] = useState<CatalogItem | null>(null);
  const dq = useDebounced(q);
  const query: CatalogQuery = { q: dq, domain, min_score: minScore ? Number(minScore) : undefined, security };
  const list = useLoad(() => api.catalog(query), [dq, domain, minScore, security]);
  // Unfiltered list to know whether the registry is empty and which domains exist.
  const all = useLoad(() => api.catalog({}), [job?.n]);
  const domains = useMemo(() => Array.from(new Set((all.data ?? []).map((s) => s.domain).filter(Boolean))).sort(), [all.data]);
  const filtered = Boolean(dq || domain || minScore || security);
  const registryEmpty = all.data !== null && all.data.length === 0;

  const runJob = (kind: 'sync' | 'discover') => setJob((j) => ({ kind, n: (j?.n ?? 0) + 1 }));
  const jobDone = () => {
    list.reload();
    all.reload();
  };

  return (
    <div className="stack">
      <div className="toolbar">
        <input
          type="search"
          className="input grow"
          placeholder="搜尋名稱、描述或 repo…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          aria-label="搜尋"
        />
        <select className="input" value={domain} onChange={(e) => setDomain(e.target.value)} aria-label="領域">
          <option value="">全部領域</option>
          {domains.map((d) => (
            <option key={d} value={d}>
              {d}
            </option>
          ))}
        </select>
        <select className="input" value={minScore} onChange={(e) => setMinScore(e.target.value)} aria-label="最低分數">
          <option value="">不限分數</option>
          <option value="50">≥ 50 分</option>
          <option value="70">≥ 70 分</option>
          <option value="85">≥ 85 分</option>
        </select>
        <select className="input" value={security} onChange={(e) => setSecurity(e.target.value as CatalogQuery['security'])} aria-label="安全狀態">
          <option value="">全部安全狀態</option>
          <option value="passed">通過安全掃描</option>
          <option value="failed">未通過安全掃描</option>
        </select>
        <div className="row gap-sm">
          <button className="btn" onClick={() => runJob('sync')}>
            同步
          </button>
          <button className="btn" onClick={() => runJob('discover')}>
            探索
          </button>
        </div>
      </div>

      {job && <JobPanel key={job.n} kind={job.kind} onDone={jobDone} />}

      {list.error && <ErrorBox message={list.error} onRetry={list.reload} />}
      {list.loading && !list.data && <Spinner />}

      {registryEmpty && !filtered ? (
        <Empty title="技能目錄還是空的">
          <p>還沒從任何來源同步過 skill。先執行一次同步，系統會依 config/sources.yaml 抓取、掃描並評分。</p>
          <button className="btn btn-primary" onClick={() => runJob('sync')}>
            先執行同步
          </button>
        </Empty>
      ) : list.data && list.data.length === 0 ? (
        <Empty title="沒有符合條件的 skill">調整搜尋字詞或篩選條件再試一次。</Empty>
      ) : (
        list.data && (
          <>
            <p className="muted small">共 {list.data.length} 個 skill，點選一列查看 SKILL.md 與安全掃描結果。</p>
            <div className="table-wrap">
              <table className="table table-click">
                <thead>
                  <tr>
                    <th>名稱</th>
                    <th className="hide-sm">領域</th>
                    <th className="num">分數</th>
                    <th>安全</th>
                    <th className="num hide-sm">Token</th>
                    <th className="hide-sm">來源</th>
                  </tr>
                </thead>
                <tbody>
                  {list.data.map((s) => (
                    <tr key={s.skill_id} onClick={() => setOpen(s)} tabIndex={0} onKeyDown={(e) => e.key === 'Enter' && setOpen(s)}>
                      <td>
                        <div className="cell-title">{s.name}</div>
                        <div className="cell-sub clamp">{s.description}</div>
                      </td>
                      <td className="hide-sm">{s.domain || '—'}</td>
                      <td className="num">{s.score_total === null ? '—' : s.score_total.toFixed(1)}</td>
                      <td>{s.security_passed ? <Badge tone="ok">通過</Badge> : <Badge tone="bad">阻擋</Badge>}</td>
                      <td className="num hide-sm">{fmtNum(s.estimated_tokens)}</td>
                      <td className="hide-sm small muted">{s.repo}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )
      )}
      {open && <SkillDrawer item={open} onClose={() => setOpen(null)} />}
    </div>
  );
}
