import { useEffect, useMemo, useState } from 'react';
import { api, type Bundle, type BundleSkill, type CatalogItem, type Collision } from '../api';
import { Badge, Empty, ErrorBox, fmtNum, shortHash, Spinner, useLoad, usePlanFlow } from '../components';
import { navigate } from '../nav';

// Port of matcher.tokenize / cosine_similarity, used only for the live (client-side) collision hint.
// The server's detect_trigger_collisions result is authoritative and shown after saving.
const STOPWORDS = new Set(['the', 'and', 'for', 'with', 'that', 'this', 'from', 'your', 'when', 'into', 'skill', 'skills', 'agent', 'use', 'using', 'based', 'tool', 'tools', 'file']);
function tokenize(text: string): string[] {
  const toks = text.toLowerCase().match(/[a-z0-9]+|[一-鿿]/g) ?? [];
  return toks.filter((t) => /[一-鿿]/.test(t) || (!STOPWORDS.has(t) && t.length > 1));
}
function cosine(a: string, b: string): number {
  const va = new Map<string, number>();
  const vb = new Map<string, number>();
  for (const t of tokenize(a)) va.set(t, (va.get(t) ?? 0) + 1);
  for (const t of tokenize(b)) vb.set(t, (vb.get(t) ?? 0) + 1);
  if (!va.size || !vb.size) return 0;
  let dot = 0;
  for (const [k, v] of va) dot += v * (vb.get(k) ?? 0);
  const na = Math.sqrt([...va.values()].reduce((s, v) => s + v * v, 0));
  const nb = Math.sqrt([...vb.values()].reduce((s, v) => s + v * v, 0));
  return dot / (na * nb);
}
function liveCollisions(items: { name: string; description: string }[], threshold = 0.72): Collision[] {
  const out: Collision[] = [];
  for (let i = 0; i < items.length; i++)
    for (let j = i + 1; j < items.length; j++) {
      const sim = cosine(`${items[i].name} ${items[i].description}`, `${items[j].name} ${items[j].description}`);
      if (sim >= threshold) out.push({ skill_a: items[i].name, skill_b: items[j].name, similarity: Math.round(sim * 1000) / 1000 });
    }
  return out;
}

export function PinStatus({ s }: { s: BundleSkill | undefined }) {
  if (!s) return <Badge tone="info">新加入，儲存後固定</Badge>;
  if (s.pending_update)
    return (
      <Badge tone="warn" title={typeof s.pending_update === 'string' ? `新版本 ${s.pending_update}` : undefined}>
        待採用
      </Badge>
    );
  if (s.pinned) return <Badge tone="ok" title={s.tree_hash ?? ''}>已固定 {shortHash(s.tree_hash, 8)}</Badge>;
  return <Badge tone="neutral">未固定</Badge>;
}

interface Draft {
  isNew: boolean;
  name: string;
  description: string;
  skills: string[];
}

function draftOf(b: Bundle): Draft {
  return { isNew: false, name: b.name, description: b.description, skills: b.skills.map((s) => s.name) };
}

export default function Bundles() {
  const bundles = useLoad(() => api.bundles(), []);
  const catalog = useLoad(() => api.catalog({}), []);
  const [selected, setSelected] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [search, setSearch] = useState('');
  const flow = usePlanFlow(() => bundles.reload());

  const list = bundles.data?.bundles ?? [];
  const current = list.find((b) => b.name === selected) ?? null;

  useEffect(() => {
    if (!bundles.data) return;
    if (draft?.isNew) return;
    const b = list.find((x) => x.name === selected) ?? list[0];
    if (b) {
      setSelected(b.name);
      setDraft(draftOf(b));
    } else {
      setDraft(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bundles.data, selected]);

  const byName = useMemo(() => {
    const m = new Map<string, CatalogItem>();
    for (const c of catalog.data ?? []) if (!m.has(c.name)) m.set(c.name, c);
    return m;
  }, [catalog.data]);

  const tokenTotal = draft ? draft.skills.reduce((s, n) => s + (byName.get(n)?.estimated_tokens ?? 0), 0) : 0;
  const unknownTokens = draft ? draft.skills.filter((n) => !byName.has(n)).length : 0;
  const collisions = useMemo(() => {
    if (!draft) return [];
    // Server-reported collisions (still applicable to the draft) + live client-side estimate for new pairs.
    const server = (current?.collisions ?? []).filter((c) => draft.skills.includes(c.skill_a) && draft.skills.includes(c.skill_b));
    const seen = new Set(server.map((c) => [c.skill_a, c.skill_b].sort().join('\n')));
    const live = liveCollisions(draft.skills.map((n) => ({ name: n, description: byName.get(n)?.description ?? '' })));
    return [...server, ...live.filter((c) => !seen.has([c.skill_a, c.skill_b].sort().join('\n')))];
  }, [draft, byName, current]);

  const dirty =
    draft !== null &&
    (draft.isNew ||
      !current ||
      draft.description !== current.description ||
      draft.skills.join('\n') !== current.skills.map((s) => s.name).join('\n'));
  const nameTaken = draft?.isNew && list.some((b) => b.name === draft.name.trim());
  const validName = draft ? /^[a-z0-9][a-z0-9-]*$/.test(draft.name.trim()) : false;

  const candidates = useMemo(() => {
    const t = search.trim().toLowerCase();
    const items = catalog.data ?? [];
    return (t ? items.filter((c) => (c.name + c.description + c.domain).toLowerCase().includes(t)) : items).slice(0, 60);
  }, [catalog.data, search]);

  const toggle = (name: string) =>
    setDraft((d) => (d ? { ...d, skills: d.skills.includes(name) ? d.skills.filter((x) => x !== name) : [...d.skills, name] } : d));

  const save = () => {
    if (!draft || !bundles.data) return;
    const etag = current?.etag ?? bundles.data.etag;
    const body = { name: draft.name.trim(), description: draft.description, skills: draft.skills, etag };
    flow.start(
      `儲存 bundle「${body.name}」前確認變更`,
      () => api.bundlePlan(body),
      async (id) => {
        await api.bundleApply(id);
        setDraft((d) => (d ? { ...d, isNew: false } : d));
        setSelected(body.name);
      },
    );
  };

  if (bundles.loading && !bundles.data) return <Spinner />;
  if (bundles.error && !bundles.data) return <ErrorBox message={bundles.error} onRetry={bundles.reload} />;

  return (
    <div className="split">
      <aside className="split-left card">
        <div className="row between">
          <h3 className="m0">Bundle 清單</h3>
          <button
            className="btn btn-sm"
            onClick={() => {
              setSelected(null);
              setDraft({ isNew: true, name: '', description: '', skills: [] });
            }}
          >
            ＋ 新增
          </button>
        </div>
        {list.length === 0 && !draft?.isNew && <p className="muted small">還沒有任何 bundle。按「新增」建立第一個。</p>}
        <ul className="pick-list">
          {list.map((b) => {
            const pending = b.skills.filter((s) => s.pending_update).length;
            return (
              <li key={b.name}>
                <button
                  className={b.name === selected && !draft?.isNew ? 'active' : ''}
                  onClick={() => {
                    setSelected(b.name);
                    setDraft(draftOf(b));
                  }}
                >
                  <span className="cell-title">{b.name}</span>
                  <span className="cell-sub">
                    {b.builtin ? '內建工具 bundle' : `${b.skills.length} 個 skill・${fmtNum(b.token_estimate)} token`}
                    {b.collisions.length > 0 && <Badge tone="warn">衝突 {b.collisions.length}</Badge>}
                    {pending > 0 && <Badge tone="warn">待採用 {pending}</Badge>}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      </aside>

      <section className="split-right stack">
        {!draft ? (
          <Empty title="沒有選取 bundle">從左側選一個 bundle，或建立新的 bundle。</Empty>
        ) : current?.builtin && !draft.isNew ? (
          <div className="card stack">
            <h3 className="m0">{current.name}</h3>
            {current.description && <p>{current.description}</p>}
            <div className="callout">
              <div>
                這是內建 bundle（模組 <code>{current.builtin}</code>），直接提供 MCP 工具、不含 skill，因此無法在這裡編輯。
                可到 Agents 頁安裝，或到 Inspector 檢視它提供的工具。
              </div>
            </div>
          </div>
        ) : (
          <>
            <div className="card stack">
              <div className="form-grid">
                <label>
                  名稱
                  <input
                    className="input"
                    value={draft.name}
                    disabled={!draft.isNew}
                    placeholder="例如 engineering-core"
                    onChange={(e) => setDraft({ ...draft, name: e.target.value })}
                  />
                  {draft.isNew && draft.name && !validName && <span className="field-err">只能用小寫英數字與連字號</span>}
                  {nameTaken && <span className="field-err">已有同名 bundle</span>}
                </label>
                <label>
                  說明
                  <input className="input" value={draft.description} onChange={(e) => setDraft({ ...draft, description: e.target.value })} />
                </label>
              </div>
              {current?.from_pack && <p className="muted small">由 pack「{current.from_pack}」產生。</p>}
              <div className="stats">
                <div className="stat">
                  <span className="stat-num">{draft.skills.length}</span>
                  <span className="stat-label">skill</span>
                </div>
                <div className="stat">
                  <span className="stat-num">{fmtNum(tokenTotal)}</span>
                  <span className="stat-label">預估 token{unknownTokens > 0 ? `（${unknownTokens} 個未知）` : ''}</span>
                </div>
                <div className={`stat ${collisions.length ? 'stat-warn' : ''}`}>
                  <span className="stat-num">{collisions.length}</span>
                  <span className="stat-label">觸發衝突</span>
                </div>
              </div>
              {collisions.length > 0 && (
                <div className="callout callout-warn">
                  <div>
                    <strong>這些 skill 的描述太相近，agent 可能選錯：</strong>
                    <ul className="tight">
                      {collisions.map((c) => (
                        <li key={c.skill_a + c.skill_b}>
                          {c.skill_a} ↔ {c.skill_b}（相似度 {c.similarity.toFixed(2)}）
                        </li>
                      ))}
                    </ul>
                  </div>
                </div>
              )}
              {draft.skills.length === 0 ? (
                <p className="muted">這個 bundle 還沒有 skill，從下方搜尋結果勾選加入。</p>
              ) : (
                <div className="table-wrap">
                  <table className="table">
                    <thead>
                      <tr>
                        <th>skill</th>
                        <th>版本固定</th>
                        <th className="num hide-sm">Token</th>
                        <th />
                      </tr>
                    </thead>
                    <tbody>
                      {draft.skills.map((n) => {
                        const s = current?.skills.find((x) => x.name === n);
                        return (
                          <tr key={n}>
                            <td>
                              <div className="cell-title">{n}</div>
                              {!byName.has(n) && catalog.data && <div className="cell-sub">目錄中找不到，MCP 仍提供固定版本</div>}
                            </td>
                            <td>
                              <PinStatus s={s} />
                              {s?.pending_update && (
                                <button className="link-btn small" onClick={() => navigate('updates')}>
                                  前往採用
                                </button>
                              )}
                            </td>
                            <td className="num hide-sm">{fmtNum(byName.get(n)?.estimated_tokens)}</td>
                            <td className="num">
                              <button className="btn btn-sm" onClick={() => toggle(n)} aria-label={`移除 ${n}`}>
                                移除
                              </button>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
              <div className="row end gap-sm">
                {dirty && !draft.isNew && current && (
                  <button className="btn" onClick={() => setDraft(draftOf(current))}>
                    還原
                  </button>
                )}
                <button className="btn btn-primary" disabled={!dirty || !validName || !!nameTaken || flow.busy} onClick={save}>
                  預覽變更並儲存…
                </button>
              </div>
            </div>

            <div className="card stack">
              <div className="row between wrap">
                <h3 className="m0">從目錄加入 skill</h3>
                <input type="search" className="input" placeholder="搜尋目錄…" value={search} onChange={(e) => setSearch(e.target.value)} aria-label="搜尋目錄" />
              </div>
              {catalog.loading && !catalog.data && <Spinner />}
              {catalog.error && <ErrorBox message={catalog.error} onRetry={catalog.reload} />}
              {catalog.data && catalog.data.length === 0 && (
                <p className="muted">
                  技能目錄是空的。請先到 <a href="#/catalog">Catalog</a> 執行同步。
                </p>
              )}
              <ul className="check-list">
                {candidates.map((c) => (
                  <li key={c.skill_id}>
                    <label>
                      <input type="checkbox" checked={draft.skills.includes(c.name)} onChange={() => toggle(c.name)} disabled={!c.security_passed} />
                      <span>
                        <span className="cell-title">{c.name}</span> <span className="muted small">{c.domain}</span>
                        {!c.security_passed && <Badge tone="bad">未通過安全掃描，不可加入</Badge>}
                        <span className="cell-sub clamp">{c.description}</span>
                      </span>
                      <span className="num small muted">{fmtNum(c.estimated_tokens)}</span>
                    </label>
                  </li>
                ))}
              </ul>
            </div>
          </>
        )}
      </section>
      {flow.modal}
    </div>
  );
}
