import { useEffect, useState } from 'react';
import { api, CONFLICT_EVENT, hasToken, MOCK_MODE, UNAUTHORIZED_EVENT, type ProjectReceipts } from './api';
import { useLoad } from './components';
import Catalog from './pages/Catalog';
import Bundles from './pages/Bundles';
import Agents from './pages/Agents';
import Inspector from './pages/Inspector';
import Receipts from './pages/Receipts';
import Updates from './pages/Updates';
import Trends from './pages/Trends';
import { navigate, PAGES, parseHash, type Route } from './nav';

function SummaryStrip({ data, error, loading }: { data: ProjectReceipts[] | null; error: string | null; loading: boolean }) {
  let body;
  if (loading && !data) body = <span className="muted small">讀取驗證收據…</span>;
  else if (error) body = <span className="muted small">收據總覽無法載入：{error}</span>;
  else if (!data || data.length === 0)
    body = (
      <span className="muted small">
        尚未登錄任何專案。在專案資料夾執行 <code>skillpack verify init</code> 後會出現在這裡。
      </span>
    );
  else
    body = data.map((p) => {
      const red = p.features.filter((f) => !f.green).length;
      const green = p.features.length - red;
      let tone = 'ok';
      let text: string;
      if (!p.exists) {
        tone = 'warn';
        text = '⚠️ 找不到專案資料夾';
      } else if (p.features.length === 0) {
        tone = 'neutral';
        text = '尚無 feature';
      } else if (red === 0) {
        text = `✅ ${green} 個 feature 全綠`;
      } else {
        tone = 'bad';
        text = `❌ ${red} 個缺口${green ? `・${green} 個全綠` : ''}`;
      }
      return (
        <button key={p.project} className={`strip-item strip-${tone}`} onClick={() => navigate('receipts', { project: p.project })} title={p.path}>
          <span className="strip-name">{p.project}</span>
          <span className="strip-text">{text}</span>
        </button>
      );
    });
  return (
    <div className="strip" aria-label="各專案驗證收據總覽">
      <span className="strip-label">收據總覽</span>
      <div className="strip-items">{body}</div>
    </div>
  );
}

export default function App() {
  const [route, setRoute] = useState<Route>(parseHash);
  const [conflict, setConflict] = useState<string | null>(null);
  const [unauthorized, setUnauthorized] = useState(!hasToken());
  const receipts = useLoad(() => api.receipts(), []);

  useEffect(() => {
    const onHash = () => setRoute(parseHash());
    const onConflict = (e: Event) => setConflict(String((e as CustomEvent).detail ?? ''));
    const onUnauth = () => setUnauthorized(true);
    window.addEventListener('hashchange', onHash);
    window.addEventListener(CONFLICT_EVENT, onConflict);
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauth);
    return () => {
      window.removeEventListener('hashchange', onHash);
      window.removeEventListener(CONFLICT_EVENT, onConflict);
      window.removeEventListener(UNAUTHORIZED_EVENT, onUnauth);
    };
  }, []);

  const current = PAGES.find((p) => p.id === route.page)!;

  return (
    <div className="shell">
      <nav className="sidebar" aria-label="主要導覽">
        <div className="brand">
          <span className="brand-mark" aria-hidden>
            ◆
          </span>
          <span>
            Skillpack
            <small>本機控制台</small>
          </span>
        </div>
        <ul>
          {PAGES.map((p) => (
            <li key={p.id}>
              <a href={`#/${p.id}`} className={p.id === route.page ? 'active' : ''} aria-current={p.id === route.page ? 'page' : undefined}>
                <span className="nav-icon" aria-hidden>
                  {p.icon}
                </span>
                <span className="nav-label">{p.label}</span>
                <span className="nav-sub">{p.sub}</span>
              </a>
            </li>
          ))}
        </ul>
        {MOCK_MODE && <div className="mock-flag">模擬資料模式</div>}
      </nav>
      <div className="main">
        <SummaryStrip data={receipts.data} error={receipts.error} loading={receipts.loading} />
        {unauthorized && (
          <div className="callout callout-error banner" role="alert">
            缺少或無效的存取權杖。請使用 <code>skillpack ui</code> 啟動時印出的完整網址（含 <code>?t=</code>）開啟控制台。
          </div>
        )}
        {conflict !== null && (
          <div className="callout callout-warn banner" role="alert">
            <span>
              <strong>資料已在其他地方被修改。</strong>為避免覆蓋，剛才的寫入已被拒絕，請重新載入頁面取得最新內容。
            </span>
            <span className="row gap-sm">
              <button className="btn btn-sm btn-primary" onClick={() => window.location.reload()}>
                重新載入
              </button>
              <button className="btn btn-sm" onClick={() => setConflict(null)}>
                稍後
              </button>
            </span>
          </div>
        )}
        <header className="page-head">
          <h1>
            {current.label}
            <span className="page-sub">{current.sub}</span>
          </h1>
        </header>
        <main className="content">
          {route.page === 'catalog' && <Catalog />}
          {route.page === 'bundles' && <Bundles />}
          {route.page === 'trends' && <Trends />}
          {route.page === 'agents' && <Agents />}
          {route.page === 'inspector' && <Inspector initialBundle={route.params.get('bundle') ?? ''} />}
          {route.page === 'receipts' && <Receipts focusProject={route.params.get('project') ?? ''} onChanged={receipts.reload} />}
          {route.page === 'updates' && <Updates />}
        </main>
      </div>
    </div>
  );
}
