import { useState } from 'react';
import { api, type UpdateItem } from '../api';
import { Badge, DiffView, Empty, ErrorBox, shortHash, Spinner, useLoad, usePlanFlow } from '../components';

const KIND: Record<string, { label: string; tone: 'info' | 'warn' }> = {
  upstream: { label: '上游變更', tone: 'info' },
  candidate: { label: '更強候選', tone: 'warn' },
};

function keyOf(u: UpdateItem): string {
  return `${u.bundle ?? ''}::${u.skill}::${u.new_hash ?? ''}`;
}

export default function Updates() {
  const updates = useLoad(() => api.updates(), []);
  const [skipped, setSkipped] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const flow = usePlanFlow(() => updates.reload());

  if (updates.loading && !updates.data) return <Spinner label="檢查更新中…" />;
  if (updates.error && !updates.data) return <ErrorBox message={updates.error} onRetry={updates.reload} />;

  const all = updates.data ?? [];
  const visible = all.filter((u) => !skipped.has(keyOf(u)));

  const adopt = (u: UpdateItem) =>
    flow.start(
      `採用「${u.skill}」的新版本`,
      () => api.updatePlan({ skill: u.skill, bundle: u.bundle ?? null, new_hash: u.new_hash ?? null }),
      (id) => api.updateApply(id),
    );

  const toggle = (k: string) =>
    setExpanded((s) => {
      const n = new Set(s);
      if (n.has(k)) n.delete(k);
      else n.add(k);
      return n;
    });

  return (
    <div className="stack">
      <div className="toolbar">
        <span className="muted small">
          同步時不會覆寫已固定版本的 skill；新版本先列為「待採用」。採用前 MCP 照常提供原本固定的版本。
        </span>
        <button className="btn" onClick={updates.reload} disabled={updates.loading}>
          重新檢查
        </button>
        {skipped.size > 0 && (
          <button className="btn" onClick={() => setSkipped(new Set())}>
            顯示已略過（{skipped.size}）
          </button>
        )}
      </div>
      {visible.length === 0 ? (
        <Empty title="沒有待採用的更新">{all.length > 0 ? '其餘項目已在這次瀏覽中略過。' : '所有固定的 skill 都是目前版本。'}</Empty>
      ) : (
        <ul className="updates">
          {visible.map((u) => {
            const k = keyOf(u);
            const kind = KIND[u.kind ?? 'upstream'] ?? { label: u.kind ?? '更新', tone: 'info' as const };
            const open = expanded.has(k);
            return (
              <li key={k} className="card stack">
                <div className="row between wrap">
                  <div>
                    <div className="row gap-sm wrap">
                      <strong>{u.skill}</strong>
                      <Badge tone="warn">待採用</Badge>
                      <Badge tone={kind.tone}>{kind.label}</Badge>
                      {u.bundle && <span className="muted small">bundle：{u.bundle}</span>}
                    </div>
                    {u.summary && <p className="m0">{u.summary}</p>}
                    <div className="cell-sub mono">
                      {shortHash(u.current_hash)} → {shortHash(u.new_hash)}
                      {u.source ? `・${u.source}` : ''}
                    </div>
                  </div>
                  <div className="row gap-sm">
                    <button className="btn" onClick={() => setSkipped((s) => new Set(s).add(k))}>
                      略過
                    </button>
                    <button className="btn btn-primary" onClick={() => adopt(u)} disabled={flow.busy}>
                      採用…
                    </button>
                  </div>
                </div>
                <button className="link-btn" onClick={() => toggle(k)} aria-expanded={open}>
                  {open ? '收合 diff' : '查看 diff'}
                </button>
                {open && <DiffView diff={u.diff} />}
              </li>
            );
          })}
        </ul>
      )}
      {flow.modal}
    </div>
  );
}
