import { useEffect, useMemo, useRef, useState } from 'react';
import { api, errorMessage, type Bundle, type JobStatus, type TrendLabel, type TrendScore } from '../api';
import { Badge, Empty, ErrorBox, Modal, Spinner, useLoad, usePlanFlow, type Tone } from '../components';

// Spec §8.3–8.4: ranked repos per label, plain-language reason, evidence links,
// and an explicit 「加入 bundle」 that goes through plan → diff → apply. Never auto-installs.

const TABS: { id: TrendLabel | ''; label: string }[] = [
  { id: '', label: '全部' },
  { id: 'hot', label: '🔥 當紅' },
  { id: 'rising', label: '📈 上升中' },
  { id: 'new', label: '🆕 新收錄' },
  { id: 'suspicious', label: '⚠️ 可疑' },
];

const LABEL_META: Record<string, { text: string; tone: Tone; help: string }> = {
  hot: { text: '🔥 當紅', tone: 'warn', help: '近 7 天 star／fork 增量、commit 與 HN 分數加權後位居前段' },
  rising: { text: '📈 上升中', tone: 'info', help: '成長加速度與同齡 repo 相比位居前段（年齡小於 180 天）' },
  new: { text: '🆕 新收錄', tone: 'ok', help: '最近新被 awesome list 收錄' },
  suspicious: { text: '⚠️ 可疑', tone: 'bad', help: 'star 成長模式異常（可能灌星），分數已調降' },
};

function fmtScore(n: number): string {
  return Number.isFinite(n) ? n.toFixed(2) : '—';
}

function fmtTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso || '—';
  return d.toLocaleString('zh-TW', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
}

// ---------- Scan job ----------

function ScanPanel({ onDone, onFinish }: { onDone: () => void; onFinish: () => void }) {
  const [status, setStatus] = useState<JobStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const doneRef = useRef(onDone);
  doneRef.current = onDone;
  const finishRef = useRef(onFinish);
  finishRef.current = onFinish;
  useEffect(() => {
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;
    const fail = (e: unknown) => {
      if (!alive) return;
      setError(errorMessage(e));
      finishRef.current();
    };
    (async () => {
      try {
        const { job_id } = await api.trendsScan();
        const poll = async () => {
          if (!alive) return;
          try {
            const s = await api.job(job_id);
            if (!alive) return;
            setStatus(s);
            if (s.status === 'done' || s.status === 'failed') {
              if (s.status === 'done') doneRef.current();
              finishRef.current();
              return;
            }
            timer = setTimeout(poll, 1000);
          } catch (e) {
            fail(e);
          }
        };
        poll();
      } catch (e) {
        fail(e);
      }
    })();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, []);
  const log = status ? (Array.isArray(status.log_tail) ? status.log_tail.join('\n') : status.log_tail) : '';
  return (
    <div className="card job">
      <div className="row between">
        <strong>
          趨勢掃描
          {status?.status === 'done' && '：完成'}
          {status?.status === 'failed' && '：失敗'}
        </strong>
        {(!status || status.status === 'running' || status.status === 'queued') && !error && <Spinner label="掃描中…" />}
      </div>
      {error && <ErrorBox message={error} />}
      {log && <pre className="code code-sm">{log}</pre>}
    </div>
  );
}

// ---------- Add to bundle ----------

function AddToBundle({ trend, onClose }: { trend: TrendScore; onClose: () => void }) {
  const bundles = useLoad(() => api.bundles(), []);
  const catalog = useLoad(() => api.catalog({}), []);
  const [picked, setPicked] = useState('');
  const [done, setDone] = useState<string | null>(null);
  // Suspicious repos (star growth looks inflated) need an explicit acknowledgement before preview;
  // the server refuses the plan without it as well.
  const suspicious = trend.labels.includes('suspicious');
  const [ack, setAck] = useState(false);
  const flow = usePlanFlow(() => {
    setDone(picked);
    bundles.reload();
  });

  const repoSkills = useMemo(() => (catalog.data ?? []).filter((c) => c.repo === trend.repo), [catalog.data, trend.repo]);
  const usable = repoSkills.filter((c) => c.security_passed);
  const blocked = repoSkills.filter((c) => !c.security_passed);
  // Builtin bundles (e.g. verify) serve tools, not skills, and cannot take new skills.
  const list = (bundles.data?.bundles ?? []).filter((b) => !b.builtin);
  const target: Bundle | undefined = list.find((b) => b.name === picked);
  const existing = new Set(target?.skills.map((s) => s.name) ?? []);
  const toAdd = usable.filter((c) => !existing.has(c.name)).map((c) => c.name);

  const preview = () => {
    if (!target || !bundles.data) return;
    const body = {
      name: target.name,
      description: target.description,
      skills: [...target.skills.map((s) => s.name), ...toAdd],
      etag: target.etag ?? bundles.data.etag,
      ...(suspicious ? { acknowledge_suspicious: ack } : {}),
    };
    flow.start(`把 ${trend.repo} 的 skill 加入「${target.name}」前確認變更`, () => api.bundlePlan(body), (id) => api.bundleApply(id));
  };

  const loading = (bundles.loading && !bundles.data) || (catalog.loading && !catalog.data);
  const error = bundles.error ?? catalog.error;

  return (
    <>
      {!flow.busy && (
      <Modal
        title={`加入 bundle：${trend.repo}`}
        onClose={onClose}
        footer={
          <>
            <button className="btn" onClick={onClose}>
              {done ? '關閉' : '取消'}
            </button>
            {!done && usable.length > 0 && (
              <button className="btn btn-primary" disabled={!target || toAdd.length === 0 || flow.busy || (suspicious && !ack)} onClick={preview}>
                預覽變更…
              </button>
            )}
          </>
        }
      >
        {loading && <Spinner />}
        {error && <ErrorBox message={error} onRetry={() => (bundles.error ? bundles.reload() : catalog.reload())} />}
        {!loading && !error && done && (
          <div className="callout callout-ok" role="status">
            已把 {trend.repo} 的 skill 加入「{done}」。這只更新 bundle 設定，不會安裝到任何 agent；需要時請到 Agents 頁另外安裝。
          </div>
        )}
        {!loading && !error && !done && repoSkills.length === 0 && (
          <div className="callout callout-warn">
            <span>
              <strong>此 repo 的 skills 尚未匯入。</strong>目錄中沒有來自 <code>{trend.repo}</code> 的 skill。趨勢掃描只會匯入前 N 名，可到 Catalog 執行同步後再回來加入。
            </span>
          </div>
        )}
        {!loading && !error && !done && repoSkills.length > 0 && (
          <>
            {suspicious && (
              <div className="callout callout-error" role="alert">
                <span>
                  <strong>⚠️ 此 repo 被標為可疑：{trend.reason || '（未提供理由）'}</strong>
                  <br />
                  star 成長模式異常，可能是灌星。加入前請先自行檢查 repo 內容。
                  <label className="row" style={{ marginTop: 8, gap: 6 }}>
                    <input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} />
                    <span>我了解此 repo 被標為可疑，仍要加入</span>
                  </label>
                </span>
              </div>
            )}
            <p className="muted small m0">
              目錄中有 {repoSkills.length} 個來自此 repo 的 skill
              {blocked.length > 0 && `，其中 ${blocked.length} 個未通過安全掃描，不會加入`}。選擇要加入的 bundle，下一步會先顯示變更預覽，確認後才寫入。
            </p>
            <ul className="tag-list">
              {repoSkills.map((c) => (
                <li key={c.skill_id}>
                  <code>{c.name}</code>
                  {!c.security_passed && <Badge tone="bad">安全掃描未通過</Badge>}
                  {c.security_passed && existing.has(c.name) && <Badge tone="neutral">已在 bundle 中</Badge>}
                </li>
              ))}
            </ul>
            {usable.length === 0 ? (
              <div className="callout callout-error">這個 repo 的 skill 都未通過安全掃描，不能加入 bundle。</div>
            ) : list.length === 0 ? (
              <p className="muted">
                還沒有任何 bundle。請先到 <a href="#/bundles">Bundles</a> 建立一個。
              </p>
            ) : (
              <fieldset className="radio-list">
                <legend className="small muted">選擇 bundle</legend>
                {list.map((b) => (
                  <label key={b.name}>
                    <input type="radio" name="trend-bundle" value={b.name} checked={picked === b.name} onChange={() => setPicked(b.name)} />
                    <span>
                      <span className="cell-title">{b.name}</span>
                      <span className="cell-sub">
                        {b.description || '（無說明）'}・{b.skills.length} 個 skill
                      </span>
                    </span>
                  </label>
                ))}
              </fieldset>
            )}
            {target && toAdd.length === 0 && usable.length > 0 && (
              <p className="muted small m0">此 repo 可加入的 skill 都已在「{target.name}」裡了。</p>
            )}
            {target && toAdd.length > 0 && (
              <p className="small m0">
                將加入 {toAdd.length} 個 skill：{toAdd.join('、')}
              </p>
            )}
          </>
        )}
      </Modal>
      )}
      {flow.modal}
    </>
  );
}

// ---------- Page ----------

function TrendRow({ t, rank, onAdd }: { t: TrendScore; rank: number; onAdd: () => void }) {
  const ev = t.evidence ?? {};
  const url = ev.url || `https://github.com/${t.repo}`;
  const paths = ev.skill_paths ?? [];
  const suspicious = t.labels.includes('suspicious');
  return (
    <tr className={`${t.estimated ? 'is-estimated' : ''} ${suspicious ? 'is-suspicious' : ''}`}>
      <td className="num rank">{rank}</td>
      <td className="trend-main">
        <a className="cell-title" href={url} target="_blank" rel="noreferrer">
          {t.repo}
        </a>
        <div className="trend-badges">
          {t.labels.map((l) => {
            const m = LABEL_META[l] ?? { text: l, tone: 'neutral' as Tone, help: '' };
            return (
              <Badge key={l} tone={m.tone} title={m.help}>
                {m.text}
              </Badge>
            );
          })}
          {t.estimated && (
            <Badge tone="neutral" title="star 歷史不足，7 天 star 增量是用 fork 增量估算">
              含估計值
            </Badge>
          )}
        </div>
        <p className="trend-reason">{t.reason || '—'}</p>
        <div className="trend-links small">
          <a href={url} target="_blank" rel="noreferrer">
            GitHub
          </a>
          {ev.forks_url && (
            <a href={ev.forks_url} target="_blank" rel="noreferrer">
              forks
            </a>
          )}
          {ev.hn_url && (
            <a href={ev.hn_url} target="_blank" rel="noreferrer">
              HN 討論
            </a>
          )}
          {ev.sources && ev.sources.length > 0 && <span className="muted">來源 {ev.sources.join('、')}</span>}
          {ev.forks_truncated && <span className="muted">fork 清單已截斷，增量可能偏低</span>}
        </div>
        <div className="show-sm small muted">
          hot {fmtScore(t.hot)}・rising {fmtScore(t.rising)}・{paths.length} 個 SKILL.md・{fmtTime(t.scanned_at)}
        </div>
      </td>
      <td className="num hide-sm">{fmtScore(t.hot)}</td>
      <td className="num hide-sm">{fmtScore(t.rising)}</td>
      <td className="hide-sm trend-paths">
        {paths.length === 0 ? (
          <span className="muted">—</span>
        ) : (
          <>
            {paths.slice(0, 3).map((p) => (
              <code key={p}>{p}</code>
            ))}
            {paths.length > 3 && <span className="muted small">另 {paths.length - 3} 個</span>}
          </>
        )}
      </td>
      <td className="hide-sm small muted nowrap">{fmtTime(t.scanned_at)}</td>
      <td className="num">
        <button className="btn btn-sm" onClick={onAdd}>
          加入 bundle
        </button>
      </td>
    </tr>
  );
}

export default function Trends() {
  const [tab, setTab] = useState<TrendLabel | ''>('');
  const [scan, setScan] = useState(0);
  const [scanning, setScanning] = useState(false);
  const [adding, setAdding] = useState<TrendScore | null>(null);
  const [tick, setTick] = useState(0);
  const list = useLoad(() => api.trends(tab, 50), [tab, tick]);
  // Unfiltered probe: decides between 「尚未掃描」 and 「此標籤沒有項目」.
  const all = useLoad(() => api.trends('', 1), [tick]);
  const neverScanned = all.data !== null && all.data.length === 0;
  const estimatedCount = (list.data ?? []).filter((t) => t.estimated).length;
  const startScan = () => {
    setScanning(true);
    setScan((n) => n + 1);
  };

  return (
    <div className="stack">
      <div className="toolbar between">
        <div className="tabs" role="tablist" aria-label="趨勢標籤">
          {TABS.map((t) => (
            <button key={t.id || 'all'} role="tab" aria-selected={tab === t.id} className={`tab${tab === t.id ? ' active' : ''}`} onClick={() => setTab(t.id)}>
              {t.label}
            </button>
          ))}
        </div>
        {all.data && all.data.length > 0 && (
          <button className="btn" onClick={startScan} disabled={scanning}>
            {scanning ? '掃描中…' : '重新掃描'}
          </button>
        )}
      </div>

      <p className="muted small m0 note">
        star 歷史要靠每日快照累積；快照不足時，7 天 star 增量會以 fork 增量估算，並在說明中標示「（估計）」。請執行 <code>skillpack trends schedule --daily</code> 安裝每日排程。這裡只列出排行，加入 bundle 前都會先預覽變更，系統不會自動安裝任何東西。
      </p>

      {scan > 0 && <ScanPanel key={scan} onDone={() => setTick((n) => n + 1)} onFinish={() => setScanning(false)} />}

      {list.error && <ErrorBox message={list.error} onRetry={list.reload} />}
      {list.loading && !list.data && <Spinner />}

      {neverScanned ? (
        <Empty title="尚未掃描">
          <p>還沒有任何趨勢資料。掃描會從 GitHub topic、程式碼搜尋、awesome list 與 HN 收集候選 repo，記錄快照並計算分數。</p>
          <button className="btn btn-primary" onClick={startScan} disabled={scanning}>
            {scanning ? '掃描中…' : '立即掃描'}
          </button>
        </Empty>
      ) : list.data && list.data.length === 0 ? (
        <Empty title="這個標籤目前沒有項目">換個標籤看看，或等下次掃描後再回來。</Empty>
      ) : (
        list.data && (
          <>
            <p className="muted small m0">
              共 {list.data.length} 個 repo
              {estimatedCount > 0 && `，其中 ${estimatedCount} 個含估計值（以淡色底標示）`}。
            </p>
            <div className="table-wrap">
              <table className="table trend-table">
                <thead>
                  <tr>
                    <th className="num">#</th>
                    <th>repo・標籤・理由</th>
                    <th className="num hide-sm" title="當紅分數">hot</th>
                    <th className="num hide-sm" title="上升分數">rising</th>
                    <th className="hide-sm">SKILL.md 路徑</th>
                    <th className="hide-sm">掃描時間</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {list.data.map((t, i) => (
                    <TrendRow key={t.repo} t={t} rank={i + 1} onAdd={() => setAdding(t)} />
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )
      )}
      {adding && <AddToBundle trend={adding} onClose={() => setAdding(null)} />}
    </div>
  );
}
