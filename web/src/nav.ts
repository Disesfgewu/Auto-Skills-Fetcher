export const PAGES = [
  { id: 'catalog', label: 'Catalog', sub: '技能目錄', icon: '◎' },
  { id: 'bundles', label: 'Bundles', sub: '技能組合', icon: '▦' },
  { id: 'trends', label: 'Trends', sub: '趨勢雷達', icon: '◬' },
  { id: 'agents', label: 'Agents', sub: '安裝狀態', icon: '⇄' },
  { id: 'inspector', label: 'Inspector', sub: 'MCP 檢視', icon: '⌕' },
  { id: 'receipts', label: 'Receipts', sub: '驗證收據', icon: '✓' },
  { id: 'updates', label: 'Updates', sub: '待更新', icon: '↻' },
] as const;

export type PageId = (typeof PAGES)[number]['id'];

export interface Route {
  page: PageId;
  params: URLSearchParams;
}

export function parseHash(): Route {
  const h = window.location.hash.replace(/^#\/?/, '');
  const [p, query = ''] = h.split('?');
  const page = (PAGES.find((x) => x.id === p)?.id ?? 'catalog') as PageId;
  return { page, params: new URLSearchParams(query) };
}

export function navigate(page: PageId, params?: Record<string, string>) {
  const q = params ? new URLSearchParams(params).toString() : '';
  window.location.hash = `/${page}${q ? `?${q}` : ''}`;
}
