import { useEffect, useState } from 'react';
import { api, errorMessage, type InspectorTool, type JsonSchema } from '../api';
import { Empty, ErrorBox, Spinner, useLoad } from '../components';

function schemaOf(t: InspectorTool): JsonSchema {
  return t.inputSchema ?? t.input_schema ?? { type: 'object', properties: {} };
}

function typeOf(s: JsonSchema): string {
  return Array.isArray(s.type) ? (s.type.find((x) => x !== 'null') ?? 'string') : (s.type ?? 'string');
}

function coerce(raw: string, s: JsonSchema): unknown {
  const t = typeOf(s);
  if (t === 'integer' || t === 'number') return raw === '' ? undefined : Number(raw);
  if (t === 'object' || t === 'array') return raw === '' ? undefined : JSON.parse(raw);
  return raw === '' ? undefined : raw;
}

/** Extracts text blocks from an MCP CallToolResult for readable display. */
function resultText(result: unknown): { text: string | null; isError: boolean } {
  if (result && typeof result === 'object') {
    const r = result as { content?: { type?: string; text?: string }[]; isError?: boolean };
    if (Array.isArray(r.content)) {
      const texts = r.content.filter((c) => c.type === 'text' && typeof c.text === 'string').map((c) => c.text as string);
      if (texts.length) return { text: texts.join('\n\n'), isError: !!r.isError };
    }
    return { text: null, isError: !!r.isError };
  }
  return { text: typeof result === 'string' ? result : null, isError: false };
}

function ToolCaller({ bundle, tool }: { bundle: string; tool: InspectorTool }) {
  const schema = schemaOf(tool);
  const props = schema.properties ?? {};
  const required = new Set(schema.required ?? []);
  const [values, setValues] = useState<Record<string, string | boolean>>({});
  const [rawMode, setRawMode] = useState(false);
  const [rawJson, setRawJson] = useState('{}');
  const [busy, setBusy] = useState(false);
  const [out, setOut] = useState<{ result?: unknown; error?: string } | null>(null);

  const call = async () => {
    setBusy(true);
    setOut(null);
    try {
      let args: Record<string, unknown>;
      if (rawMode) {
        args = JSON.parse(rawJson || '{}');
      } else {
        args = {};
        for (const [k, s] of Object.entries(props)) {
          const v = values[k];
          if (typeOf(s) === 'boolean') {
            if (v !== undefined) args[k] = v;
          } else {
            const c = coerce(typeof v === 'string' ? v : '', s);
            if (c !== undefined) args[k] = c;
          }
        }
      }
      const r = await api.inspectorCall(bundle, tool.name, args);
      setOut({ result: r.result });
    } catch (e) {
      setOut({ error: e instanceof SyntaxError ? `參數不是合法 JSON：${e.message}` : errorMessage(e) });
    } finally {
      setBusy(false);
    }
  };

  const missing = !rawMode && [...required].some((k) => typeOf(props[k] ?? {}) !== 'boolean' && !values[k]);
  const rt = out?.result !== undefined ? resultText(out.result) : null;

  return (
    <div className="stack">
      <div className="row between wrap">
        <span className="muted small">試呼叫會實際執行這個 tool（只讀，不會寫入 skill）。</span>
        <label className="row gap-sm small">
          <input type="checkbox" checked={rawMode} onChange={(e) => setRawMode(e.target.checked)} />
          直接編輯 JSON
        </label>
      </div>
      {rawMode ? (
        <textarea className="input mono" rows={6} value={rawJson} onChange={(e) => setRawJson(e.target.value)} aria-label="參數 JSON" />
      ) : Object.keys(props).length === 0 ? (
        <p className="muted small">這個 tool 不需要參數。</p>
      ) : (
        <div className="form-grid">
          {Object.entries(props).map(([k, s]) => {
            const t = typeOf(s);
            return (
              <label key={k}>
                <span>
                  <code>{k}</code>
                  {required.has(k) && <span className="req"> *</span>} <span className="muted small">{t}</span>
                </span>
                {t === 'boolean' ? (
                  <input type="checkbox" checked={!!values[k]} onChange={(e) => setValues({ ...values, [k]: e.target.checked })} />
                ) : s.enum ? (
                  <select className="input" value={String(values[k] ?? '')} onChange={(e) => setValues({ ...values, [k]: e.target.value })}>
                    <option value="">（未指定）</option>
                    {s.enum.map((x) => (
                      <option key={String(x)} value={String(x)}>
                        {String(x)}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    className="input"
                    type={t === 'integer' || t === 'number' ? 'number' : 'text'}
                    placeholder={s.default !== undefined ? `預設 ${JSON.stringify(s.default)}` : t === 'object' || t === 'array' ? 'JSON' : ''}
                    value={String(values[k] ?? '')}
                    onChange={(e) => setValues({ ...values, [k]: e.target.value })}
                  />
                )}
                {s.description && <span className="cell-sub">{s.description}</span>}
              </label>
            );
          })}
        </div>
      )}
      <div className="row end">
        <button className="btn btn-primary" onClick={call} disabled={busy || missing}>
          {busy ? '呼叫中…' : '試呼叫'}
        </button>
      </div>
      {out?.error && <ErrorBox message={out.error} />}
      {rt && (
        <div className="stack">
          {rt.isError && <div className="callout callout-error">tool 回傳錯誤（isError）。</div>}
          {rt.text !== null ? <pre className="code">{rt.text}</pre> : <pre className="code">{JSON.stringify(out?.result, null, 2)}</pre>}
        </div>
      )}
    </div>
  );
}

export default function Inspector({ initialBundle }: { initialBundle: string }) {
  const bundles = useLoad(() => api.bundles(), []);
  const [bundle, setBundle] = useState(initialBundle);
  const [openTool, setOpenTool] = useState<string | null>(null);
  const info = useLoad(() => (bundle ? api.inspector(bundle) : Promise.resolve(null)), [bundle]);
  const builtin = !!bundles.data?.bundles.find((b) => b.name === bundle)?.builtin;

  useEffect(() => {
    if (!bundle && bundles.data?.bundles.length) setBundle(bundles.data.bundles[0].name);
  }, [bundles.data, bundle]);

  if (bundles.loading && !bundles.data) return <Spinner />;
  if (bundles.error && !bundles.data) return <ErrorBox message={bundles.error} onRetry={bundles.reload} />;
  if (!bundles.data?.bundles.length)
    return (
      <Empty title="還沒有 bundle 可以檢視">
        先到 <a href="#/bundles">Bundles</a> 建立 bundle。
      </Empty>
    );

  return (
    <div className="stack">
      <div className="toolbar">
        <label className="row gap-sm">
          Bundle
          <select
            className="input"
            value={bundle}
            onChange={(e) => {
              setBundle(e.target.value);
              setOpenTool(null);
            }}
          >
            {bundles.data.bundles.map((b) => (
              <option key={b.name} value={b.name}>
                {b.name}
              </option>
            ))}
          </select>
        </label>
        <button className="btn" onClick={info.reload} disabled={info.loading}>
          重新啟動並讀取
        </button>
        <span className="muted small">會以 stdio 實際啟動這個 bundle 的 MCP server，列出 agent 看到的內容。</span>
      </div>
      {info.loading && <Spinner label="啟動 MCP server 中…" />}
      {info.error && <ErrorBox message={`無法啟動 MCP server：${info.error}`} onRetry={info.reload} />}
      {info.data && !info.loading && (
        <div className="grid-2">
          <section className="card stack">
            <h3 className="m0">Tools（{info.data.tools.length}）</h3>
            {info.data.tools.length === 0 && <p className="muted">沒有 tool。</p>}
            <ul className="acc">
              {info.data.tools.map((t) => (
                <li key={t.name} className={openTool === t.name ? 'open' : ''}>
                  <button className="acc-head" onClick={() => setOpenTool(openTool === t.name ? null : t.name)} aria-expanded={openTool === t.name}>
                    <code>{t.name}</code>
                    <span className="cell-sub">{t.description}</span>
                  </button>
                  {openTool === t.name && (
                    <div className="acc-body">
                      {builtin ? (
                        <p className="muted small">內建 bundle 的工具會寫入專案（spec、claim、測試紀錄），這裡只列出、不提供試呼叫。</p>
                      ) : (
                        <ToolCaller key={bundle + t.name} bundle={bundle} tool={t} />
                      )}
                    </div>
                  )}
                </li>
              ))}
            </ul>
          </section>
          <section className="card stack">
            <h3 className="m0">Resources（{info.data.resources.length}）</h3>
            {info.data.resources.length === 0 ? (
              <p className="muted">沒有 resource。</p>
            ) : (
              <ul className="file-list">
                {info.data.resources.map((r) => (
                  <li key={r.uri}>
                    <code>{r.uri}</code>
                    <div className="cell-sub">
                      {r.name}
                      {r.mimeType ? `・${r.mimeType}` : ''}
                      {r.description ? `・${r.description}` : ''}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
