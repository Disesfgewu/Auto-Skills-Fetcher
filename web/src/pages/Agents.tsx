import { useState } from 'react';
import { api, type AgentAction, type AgentInfo } from '../api';
import { Badge, Empty, ErrorBox, Spinner, useLoad, usePlanFlow } from '../components';

const AGENT_LABEL: Record<string, string> = {
  claude: 'Claude Code',
  codex: 'Codex',
  agy: 'Antigravity',
  gemini: 'Gemini CLI',
};

const ACTION_LABEL: Record<AgentAction, string> = { install: '安裝', uninstall: '移除', rollback: '還原' };

export default function Agents() {
  const agents = useLoad(() => api.agents(), []);
  const bundles = useLoad(() => api.bundles(), []);
  const [scope, setScope] = useState('user');
  const [native, setNative] = useState(false);
  const [rollbackAgent, setRollbackAgent] = useState('');
  const [rollbackBundle, setRollbackBundle] = useState('');
  const flow = usePlanFlow(() => agents.reload());

  const run = (action: AgentAction, bundle: string, targets: AgentInfo[]) => {
    const names = targets.filter((a) => a.detected).map((a) => a.agent);
    if (names.length === 0) return;
    const who = names.map((n) => AGENT_LABEL[n] ?? n).join('、');
    flow.start(
      `${ACTION_LABEL[action]}「${bundle}」→ ${who}：確認變更`,
      () => api.agentPlan({ bundle, agents: names, scope, action, native }),
      (id) => api.agentApply(id),
    );
  };

  if ((agents.loading && !agents.data) || (bundles.loading && !bundles.data)) return <Spinner />;
  if (agents.error && !agents.data) return <ErrorBox message={agents.error} onRetry={agents.reload} />;

  const agentList = agents.data ?? [];
  const bundleNames = Array.from(
    new Set([...(bundles.data?.bundles.map((b) => b.name) ?? []), ...agentList.flatMap((a) => a.installed_bundles)]),
  );
  const detected = agentList.filter((a) => a.detected);
  const installedFor = (agent: string) => agentList.find((a) => a.agent === agent)?.installed_bundles ?? [];

  return (
    <div className="stack">
      {bundles.error && <ErrorBox message={`bundle 清單無法載入：${bundles.error}`} onRetry={bundles.reload} />}
      <div className="agent-cards">
        {agentList.map((a) => (
          <div key={a.agent} className={`card agent-card ${a.detected ? '' : 'is-off'}`}>
            <div className="row between">
              <strong>{AGENT_LABEL[a.agent] ?? a.agent}</strong>
              {a.detected ? <Badge tone="ok">已偵測</Badge> : <Badge tone="neutral">未偵測到</Badge>}
            </div>
            <div className="cell-sub mono">{a.detected ? a.cli_path : `找不到 ${a.agent} 指令，安裝後重新整理`}</div>
            <div className="small muted">已安裝 {a.installed_bundles.length} 個 bundle</div>
          </div>
        ))}
      </div>

      <div className="toolbar">
        <label className="row gap-sm">
          安裝範圍
          <select className="input" value={scope} onChange={(e) => setScope(e.target.value)}>
            <option value="user">使用者（全域）</option>
            <option value="project">專案</option>
            <option value="local">本機（僅此專案、不進版控）</option>
          </select>
        </label>
        <label className="row gap-sm" title="除了 MCP，也把 skill 檔案直接放進 agent 的原生 skills 目錄（目前僅 Claude Code 支援）">
          <input type="checkbox" checked={native} onChange={(e) => setNative(e.target.checked)} />
          同時原生安裝
        </label>
        <span className="muted small">範圍只對 Claude Code 生效；其他 agent 一律寫入使用者設定。</span>
      </div>

      {agentList.length === 0 ? (
        <Empty title="沒有支援的 agent">伺服器沒有回報任何 agent。</Empty>
      ) : bundleNames.length === 0 ? (
        <Empty title="還沒有 bundle">
          先到 <a href="#/bundles">Bundles</a> 建立一個 bundle，再回來安裝到 agent。
        </Empty>
      ) : (
        <div className="table-wrap">
          <table className="table matrix">
            <thead>
              <tr>
                <th>Bundle ＼ Agent</th>
                {agentList.map((a) => (
                  <th key={a.agent} className="center">
                    {AGENT_LABEL[a.agent] ?? a.agent}
                    {!a.detected && <div className="cell-sub">未偵測到</div>}
                  </th>
                ))}
                <th className="center">全部</th>
              </tr>
            </thead>
            <tbody>
              {bundleNames.map((b) => {
                const missingFrom = detected.filter((a) => !a.installed_bundles.includes(b));
                const known = bundles.data?.bundles.some((x) => x.name === b) ?? true;
                return (
                  <tr key={b}>
                    <td>
                      <div className="cell-title">{b}</div>
                      {!known && <div className="cell-sub">bundles.yaml 中已不存在</div>}
                    </td>
                    {agentList.map((a) => {
                      const on = a.installed_bundles.includes(b);
                      return (
                        <td key={a.agent} className="center">
                          <div className="cell-stack">
                            {on ? <Badge tone="ok">已安裝</Badge> : <span className="muted small">未安裝</span>}
                            <button
                              className={`btn btn-sm ${on ? '' : 'btn-primary'}`}
                              disabled={!a.detected || flow.busy || (!on && !known)}
                              title={!a.detected ? `未偵測到 ${AGENT_LABEL[a.agent] ?? a.agent}` : undefined}
                              onClick={() => run(on ? 'uninstall' : 'install', b, [a])}
                            >
                              {on ? '移除' : '安裝'}
                            </button>
                          </div>
                        </td>
                      );
                    })}
                    <td className="center">
                      <button
                        className="btn btn-sm"
                        disabled={missingFrom.length === 0 || flow.busy || !known}
                        onClick={() => run('install', b, missingFrom)}
                      >
                        裝到全部已偵測
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      <div className="card stack">
        <h3 className="m0">Rollback</h3>
        <p className="muted small">把 agent 設定還原到上一次安裝或移除之前自動建立的備份。同樣會先顯示 diff。</p>
        <div className="toolbar">
          <select className="input" value={rollbackAgent} onChange={(e) => setRollbackAgent(e.target.value)} aria-label="選擇 agent">
            <option value="">選擇 agent…</option>
            {detected.map((a) => (
              <option key={a.agent} value={a.agent}>
                {AGENT_LABEL[a.agent] ?? a.agent}
              </option>
            ))}
          </select>
          <select className="input" value={rollbackBundle} onChange={(e) => setRollbackBundle(e.target.value)} aria-label="選擇 bundle" disabled={!rollbackAgent}>
            <option value="">選擇 bundle…</option>
            {bundleNames.map((b) => (
              <option key={b} value={b}>
                {b}
                {rollbackAgent && installedFor(rollbackAgent).includes(b) ? '（已安裝）' : ''}
              </option>
            ))}
          </select>
          <button
            className="btn"
            disabled={!rollbackAgent || !rollbackBundle || flow.busy}
            onClick={() => run('rollback', rollbackBundle, agentList.filter((a) => a.agent === rollbackAgent))}
          >
            預覽還原…
          </button>
        </div>
      </div>
      {flow.modal}
    </div>
  );
}
