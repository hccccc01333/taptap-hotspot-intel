import { useEffect, useMemo, useState, type ReactNode } from 'react';
import './v4-home.css';

/**
 * V4 交付首页（默认入口）。
 *
 * 只展示两个静态导出的真实内容，不请求后端、不写任何状态：
 * - `spatial/public/v4-showcase.json`：研究交付索引、流水线统计、边界声明；
 * - `spatial/public/v4-deliveries/index.json`：公开静态交付与 preview.html 链接。
 *
 * 数据缺失或读取失败时给出明确说明，不用推断值填空；两个文件独立容错，
 * 只坏一个时页面继续展示另一个可用的部分。
 */

const BASE = import.meta.env.BASE_URL.replace(/\/?$/, '/');
const SHOWCASE_URL = `${BASE}v4-showcase.json`;
const INDEX_URL = `${BASE}v4-deliveries/index.json`;
const EVIDENCE_HREF = '?version=4&view=evidence';
const V3_HREF = '?version=3';
const PAGE_SIZE = 12;

type Source = 'research' | 'public';

const SOURCE_LABELS: Record<Source, string> = {
  research: '研究交付',
  public: '公开静态交付',
};

const STATUS_LABELS: Record<string, string> = {
  needs_review: '待人工审核',
  draft: '草稿',
  approved: '已人工通过',
  unreviewed: '未审核',
  unknown: '状态未知',
};

/** 展示顺序；不在表里的自定义状态排在已知状态之后，按原值显示。 */
const STATUS_ORDER = ['needs_review', 'draft', 'approved', 'unreviewed', 'unknown'];

const RISK_LABELS: Record<string, string> = {
  independent_fact_check_pending: '独立事实核验待完成',
  human_approval_pending: '人工审核待完成',
  signal_only_not_fact_pack: '仅信号卡，不是事件事实包',
  publication_not_authorized: '未获发布许可',
};

const TIME_FORMAT = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai',
  year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit',
});

const NUMBER_FORMAT = new Intl.NumberFormat('zh-CN');

type DeliveryItem = {
  event_id?: string | null;
  title?: string | null;
  kind?: string | null;
  status?: string | null;
  checks_passed?: boolean | null;
  review_status?: string | null;
  review_risks?: string[] | null;
  published_at?: string | null;
  preview?: string | null;
};

type DeliveryIndexFile = {
  schema?: string;
  generated_at?: string | null;
  deliveries?: DeliveryItem[] | null;
  note?: string | null;
};

type ResearchSummary = {
  discovered?: number | null;
  unique_events?: number | null;
  processed?: number | null;
  facts_verified?: number | null;
  facts_delivered?: number | null;
  unknowns_total?: number | null;
};

type ResearchIndex = {
  available?: boolean;
  generated_at?: string | null;
  total?: number | null;
  needs_review?: number | null;
  checks_passed?: number | null;
  items?: DeliveryItem[] | null;
  summary?: ResearchSummary | null;
  note?: string | null;
};

type PublicIndex = {
  available?: boolean;
  generated_at?: string | null;
  total?: number | null;
  needs_review?: number | null;
  checks_passed?: number | null;
  items?: DeliveryItem[] | null;
  note?: string | null;
};

type ShowcaseFile = {
  schema?: string;
  generated_at?: string | null;
  summary?: {
    deliveries?: { public_total?: number | null; research_total?: number | null } | null;
  } | null;
  deliveries?: { public_index?: PublicIndex | null; research?: ResearchIndex | null } | null;
  boundaries?: {
    is_realtime?: boolean | null;
    production_default?: string | null;
    auto_publish?: boolean | null;
    human_reviewed_deliveries?: number | null;
  } | null;
  gaps?: unknown[] | null;
};

type FeedItem = {
  key: string;
  source: Source;
  eventId: string;
  title: string;
  time: Date | null;
  status: string;
  checks: boolean | null;
  risks: string[];
  href: string | null;
};

/** 带时区的时间原样解析；无时区的按流水线本地口径 +08:00 解读。 */
const NAIVE_TIME = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?(\.\d+)?$/;

function parseWhen(value?: string | null): Date | null {
  if (typeof value !== 'string') return null;
  const text = value.trim();
  if (!text) return null;
  const normalized = NAIVE_TIME.test(text) ? `${text.replace(' ', 'T')}+08:00` : text;
  const date = new Date(normalized);
  return Number.isNaN(date.getTime()) ? null : date;
}

function formatWhen(date: Date | null): string {
  return date ? TIME_FORMAT.format(date) : '—';
}

function count(value?: number | null): string {
  return typeof value === 'number' && Number.isFinite(value) ? NUMBER_FORMAT.format(value) : '—';
}

function textOf(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function statusKey(value: string): string {
  return value || 'unknown';
}

function statusLabel(key: string): string {
  return STATUS_LABELS[key] || key;
}

function statusTone(key: string): string {
  if (key === 'approved') return 'is-ok';
  if (key === 'needs_review') return 'is-warn';
  if (key === 'draft') return 'is-draft';
  return 'is-unknown';
}

function riskLabel(value: string): string {
  return RISK_LABELS[value] || value;
}

function readItems(value: unknown): DeliveryItem[] {
  return Array.isArray(value)
    ? value.filter((item): item is DeliveryItem => !!item && typeof item === 'object')
    : [];
}

function reviewStatusOf(item: DeliveryItem): string {
  return statusKey(textOf(item.review_status) || textOf(item.status));
}

function countByReviewStatus(items: DeliveryItem[], expected: string): number {
  return items.filter((item) => reviewStatusOf(item) === expected).length;
}

function countChecks(items: DeliveryItem[], passed: boolean): number {
  return items.filter((item) => item.checks_passed === passed).length;
}

function toFeedItem(
  source: Source,
  raw: DeliveryItem,
  previews: Map<string, string>,
  sequence: number,
): FeedItem | null {
  const eventId = textOf(raw.event_id);
  const title = textOf(raw.title);
  if (!eventId && !title) return null;
  const identity = eventId || title;
  return {
    key: `${source}:${identity}:${sequence}`,
    source,
    eventId: eventId || '无事件 ID',
    title: title || '未命名交付',
    time: parseWhen(raw.published_at),
    status: reviewStatusOf(raw),
    checks: typeof raw.checks_passed === 'boolean' ? raw.checks_passed : null,
    risks: Array.isArray(raw.review_risks)
      ? raw.review_risks.filter((risk): risk is string => typeof risk === 'string' && risk.trim() !== '')
      : [],
    href: eventId ? previews.get(eventId) || null : null,
  };
}

function compareFeed(left: FeedItem, right: FeedItem): number {
  const leftTime = left.time ? left.time.getTime() : Number.NEGATIVE_INFINITY;
  const rightTime = right.time ? right.time.getTime() : Number.NEGATIVE_INFINITY;
  if (leftTime !== rightTime) return rightTime - leftTime;
  return left.title.localeCompare(right.title, 'zh-CN');
}

function errorMessage(reason: unknown): string {
  return reason instanceof Error ? reason.message : '读取失败（原因未知）。';
}

async function loadJson<T>(url: string, label: string, signal: AbortSignal): Promise<T> {
  let response: Response;
  try {
    response = await fetch(url, { cache: 'no-store', signal });
  } catch (reason) {
    if (reason instanceof DOMException && reason.name === 'AbortError') throw reason;
    throw new Error(`无法读取 ${label}：文件可能尚未生成，或静态资源不可访问。`);
  }
  if (!response.ok) {
    throw new Error(`读取 ${label} 失败（HTTP ${response.status}）。`);
  }
  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new Error(`${label} 不是有效的 JSON。`);
  }
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new Error(`${label} 不是 JSON 对象。`);
  }
  return payload as T;
}

function SectionHead({ eyebrow, title, children }: {
  eyebrow: string; title: string; children?: ReactNode;
}) {
  return (
    <header className="v4h-section-head">
      <p className="v4h-eyebrow">{eyebrow}</p>
      <h2>{title}</h2>
      {children && <div className="v4h-section-note">{children}</div>}
    </header>
  );
}

function Stat({ label, value, detail }: { label: string; value: string; detail: string }) {
  return (
    <div className="v4h-stat">
      <span>{label}</span>
      <b>{value}</b>
      <small>{detail}</small>
    </div>
  );
}

function DeliveryCard({ item }: { item: FeedItem }) {
  const checkText = item.checks === true
    ? '自动检查通过'
    : item.checks === false ? '自动检查待补' : '检查状态未知';
  const checkClass = item.checks === true ? 'is-ok' : item.checks === false ? 'is-warn' : 'is-none';
  return (
    <article className="v4h-card">
      <div className="v4h-card-top">
        <span className={`v4h-source v4h-source-${item.source}`}>{SOURCE_LABELS[item.source]}</span>
        <span className={`v4h-badge ${statusTone(item.status)}`}>{statusLabel(item.status)}</span>
      </div>
      <h3 className="v4h-card-title">
        {item.href
          ? <a href={item.href} target="_blank" rel="noreferrer">{item.title}</a>
          : <span>{item.title}</span>}
      </h3>
      <p className="v4h-card-meta">
        <span>{formatWhen(item.time)}</span>
        <span className="v4h-card-id">{item.eventId}</span>
      </p>
      <div className="v4h-card-foot">
        <span className={`v4h-check ${checkClass}`}>{checkText}</span>
        {item.risks.length > 0 && (
          <span className="v4h-risks">待办：{item.risks.map(riskLabel).join('、')}</span>
        )}
        {item.href
          ? <span className="v4h-preview">打开公开预览 ↗</span>
          : <span className="v4h-nolink">无公开预览</span>}
      </div>
    </article>
  );
}

export default function V4Home() {
  const [showcase, setShowcase] = useState<ShowcaseFile | null>(null);
  const [indexFile, setIndexFile] = useState<DeliveryIndexFile | null>(null);
  const [showcaseError, setShowcaseError] = useState('');
  const [indexError, setIndexError] = useState('');
  const [loading, setLoading] = useState(true);
  const [reloadKey, setReloadKey] = useState(0);
  const [sourceFilter, setSourceFilter] = useState<'all' | Source>('all');
  const [statusFilter, setStatusFilter] = useState('all');
  const [query, setQuery] = useState('');
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    document.title = 'V4 交付首页 · TapTap V4';
    const controller = new AbortController();
    setLoading(true);
    setShowcaseError('');
    setIndexError('');
    void (async () => {
      const [showcaseResult, indexResult] = await Promise.allSettled([
        loadJson<ShowcaseFile>(SHOWCASE_URL, 'v4-showcase.json', controller.signal),
        loadJson<DeliveryIndexFile>(INDEX_URL, 'v4-deliveries/index.json', controller.signal),
      ]);
      if (controller.signal.aborted) return;
      if (showcaseResult.status === 'fulfilled') setShowcase(showcaseResult.value);
      else setShowcaseError(errorMessage(showcaseResult.reason));
      if (indexResult.status === 'fulfilled') setIndexFile(indexResult.value);
      else setIndexError(errorMessage(indexResult.reason));
      setLoading(false);
    })();
    return () => controller.abort();
  }, [reloadKey]);

  const research = showcase?.deliveries?.research ?? null;
  const publicIndex = showcase?.deliveries?.public_index ?? null;
  const summary = research?.summary ?? null;
  const boundaries = showcase?.boundaries ?? null;
  const gaps = Array.isArray(showcase?.gaps) ? showcase.gaps : null;

  const researchItems = useMemo(
    () => readItems(showcase?.deliveries?.research?.items),
    [showcase],
  );

  // 公开交付优先用 index.json（它带 preview 字段）；索引不可读时退回 showcase 里的条目，
  // 此时没有 preview 字段，卡片只展示名称/时间/状态，不拼推测链接。
  const publicItems = useMemo(
    () => (indexFile ? readItems(indexFile.deliveries) : readItems(showcase?.deliveries?.public_index?.items)),
    [indexFile, showcase],
  );

  const feed = useMemo<FeedItem[]>(() => {
    const previews = new Map<string, string>();
    if (indexFile) {
      for (const item of readItems(indexFile.deliveries)) {
        const eventId = textOf(item.event_id);
        const preview = textOf(item.preview).replace(/^\/+/, '');
        if (eventId && preview) {
          previews.set(eventId, `${BASE}v4-deliveries/${preview}`);
        }
      }
    }
    const items: FeedItem[] = [];
    for (const item of researchItems) {
      const entry = toFeedItem('research', item, previews, items.length);
      if (entry) items.push(entry);
    }
    for (const item of publicItems) {
      const entry = toFeedItem('public', item, previews, items.length);
      if (entry) items.push(entry);
    }
    return items.sort(compareFeed);
  }, [indexFile, researchItems, publicItems]);

  const statusCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const item of feed) counts.set(item.status, (counts.get(item.status) ?? 0) + 1);
    return counts;
  }, [feed]);

  const statusOptions = useMemo(() => {
    return [...statusCounts.keys()].sort((left, right) => {
      const leftIndex = STATUS_ORDER.indexOf(left);
      const rightIndex = STATUS_ORDER.indexOf(right);
      return (leftIndex === -1 ? STATUS_ORDER.length : leftIndex)
        - (rightIndex === -1 ? STATUS_ORDER.length : rightIndex);
    });
  }, [statusCounts]);

  const sourceCounts = useMemo(() => ({
    research: feed.filter((item) => item.source === 'research').length,
    public: feed.filter((item) => item.source === 'public').length,
  }), [feed]);

  const normalizedQuery = query.trim().toLowerCase();
  const visible = useMemo(() => {
    return feed.filter((item) => {
      if (sourceFilter !== 'all' && item.source !== sourceFilter) return false;
      if (statusFilter !== 'all' && item.status !== statusFilter) return false;
      if (!normalizedQuery) return true;
      const haystack = [
        item.title,
        item.eventId,
        statusLabel(item.status),
        SOURCE_LABELS[item.source],
        ...item.risks.map(riskLabel),
      ].join(' ').toLowerCase();
      return haystack.includes(normalizedQuery);
    });
  }, [feed, sourceFilter, statusFilter, normalizedQuery]);

  const shown = expanded ? visible : visible.slice(0, PAGE_SIZE);
  const filtered = sourceFilter !== 'all' || statusFilter !== 'all' || normalizedQuery !== '';

  const publicTotal = publicIndex?.total ?? (indexFile ? publicItems.length : null);
  const publicChecks = publicIndex?.checks_passed
    ?? (publicItems.length ? countChecks(publicItems, true) : null);
  const publicNeedsReview = publicIndex?.needs_review
    ?? (publicItems.length ? countByReviewStatus(publicItems, 'needs_review') : null);
  const researchChecks = research?.checks_passed
    ?? (researchItems.length ? countChecks(researchItems, true) : null);
  const researchNeedsReview = research?.needs_review
    ?? (researchItems.length ? countByReviewStatus(researchItems, 'needs_review') : null);

  const generatedAt = parseWhen(showcase?.generated_at) ?? parseWhen(indexFile?.generated_at);
  const latestTime = feed.reduce<Date | null>((latest, item) => {
    if (!item.time) return latest;
    return !latest || item.time.getTime() > latest.getTime() ? item.time : latest;
  }, null);
  const bothFailed = !loading && Boolean(showcaseError) && Boolean(indexError);

  function resetFilters() {
    setSourceFilter('all');
    setStatusFilter('all');
    setQuery('');
    setExpanded(false);
  }

  return (
    <div className="v4h">
      <header className="v4h-header">
        <a className="v4h-brand" href="?version=4">
          <span className="v4h-brand-mark">V4</span>
          <span>TapTap 情报系统 <small>V4 交付首页</small></span>
        </a>
        <nav aria-label="页面入口">
          <a href="?version=4" aria-current="page">交付首页</a>
          <a href={EVIDENCE_HREF}>证据页</a>
          <a href={V3_HREF}>V3 工作台</a>
          <a href="?version=2">V2</a>
          <a href="?version=1">V1</a>
        </nav>
      </header>

      <p className="v4h-topnote">
        个人项目 · V4 默认 · 机器检查，未人工审核 ·
        {' '}
        <a href={V3_HREF}>V3 回滚</a>
        {' · '}
        <a href={EVIDENCE_HREF}>证据页</a>
      </p>

      <main className="v4h-main">
        {loading && <p className="v4h-loading" role="status">正在读取 V4 交付数据…</p>}

        {bothFailed && (
          <section className="v4h-error" role="alert">
            <p className="v4h-eyebrow">V4 / DATA UNAVAILABLE</p>
            <h1>暂时无法读取交付数据</h1>
            <p>{showcaseError}</p>
            <p>{indexError}</p>
            <p>请在仓库根目录重新生成静态导出后刷新本页；页面不会用推断数据填空。</p>
            <p className="v4h-hint">
              <code>python -X utf8 scripts/export_v4_showcase.py</code>
              <br />
              <code>python -X utf8 scripts/export_v4_deliveries_public.py</code>
            </p>
            <div className="v4h-error-actions">
              <button type="button" onClick={() => setReloadKey((value) => value + 1)}>重试</button>
              <a href={V3_HREF}>返回 V3 工作台</a>
            </div>
          </section>
        )}

        {!loading && !bothFailed && (
          <>
            {(showcaseError || indexError) && (
              <div className="v4h-warn" role="alert">
                <b>部分数据不可用</b>
                {showcaseError && <p>{showcaseError}</p>}
                {indexError && <p>{indexError}</p>}
                <p>页面只展示已成功读取的部分，缺失的统计显示「—」，不补造内容。</p>
                <button type="button" onClick={() => setReloadKey((value) => value + 1)}>重新读取</button>
              </div>
            )}

            <section className="v4h-hero">
              <p className="v4h-eyebrow">V4 / DELIVERY HOME</p>
              <h1>V4 实际交付了什么，一页看清</h1>
              <p className="v4h-lede">
                默认入口展示 V4 的交付结果：研究流水线产出的事件与事实、公开静态交付的可打开预览。
                内容都是仓库导出快照，只经过机器检查、<b>未人工审核</b>；架构、评测与门禁细节在
                <a href={EVIDENCE_HREF}>证据页</a>，需要回退时走 <a href={V3_HREF}>V3 工作台</a>。
              </p>
              <div className="v4h-meta">
                <span>数据生成：{formatWhen(generatedAt)}</span>
                <span className="v4h-chip">交付记录 {count(feed.length)} 条</span>
                {latestTime && <span className="v4h-chip">最新一条 {formatWhen(latestTime)}</span>}
                <span className="v4h-chip">
                  人工审核 {count(boundaries?.human_reviewed_deliveries)} 条
                </span>
                {gaps && <span className="v4h-chip">缺失输入 {count(gaps.length)} 项</span>}
              </div>
            </section>

            <section className="v4h-stats" aria-label="研究交付统计">
              <Stat
                label="事件"
                value={count(summary?.unique_events)}
                detail={summary
                  ? `发现线索 ${count(summary.discovered)} · 已处理 ${count(summary.processed)}`
                  : '流水线汇总缺失，未推断事件数'}
              />
              <Stat
                label="事实"
                value={count(summary?.facts_verified)}
                detail={summary
                  ? `进入交付 ${count(summary.facts_delivered)} · 未知项 ${count(summary.unknowns_total)}`
                  : '流水线汇总缺失，未推断事实数'}
              />
              <Stat
                label="研究交付"
                value={count(research?.total)}
                detail={`自动检查通过 ${count(researchChecks)} · 待人工审核 ${count(researchNeedsReview)}`}
              />
              <Stat
                label="公开交付"
                value={count(publicTotal)}
                detail={`自动检查通过 ${count(publicChecks)} · 待人工审核 ${count(publicNeedsReview)}`}
              />
            </section>

            <section className="v4h-section" id="deliveries">
              <SectionHead eyebrow="01 / DELIVERIES" title="最近交付">
                研究交付来自 <code>v4-showcase.json</code> 的研究索引，公开交付来自
                <code>v4-deliveries/index.json</code>。同一事件可能在两个导出里各出现一次，
                状态以各自记录为准；卡片按发布时间倒序，自动检查通过不等于人工审核。
              </SectionHead>

              <div className="v4h-toolbar">
                <div className="v4h-field v4h-search">
                  <label htmlFor="v4h-query">搜索</label>
                  <input
                    id="v4h-query"
                    type="search"
                    value={query}
                    placeholder="标题、事件 ID、状态或待办"
                    autoComplete="off"
                    onChange={(event) => {
                      setQuery(event.target.value);
                      setExpanded(false);
                    }}
                  />
                </div>
                <div className="v4h-field">
                  <label htmlFor="v4h-status">状态</label>
                  <select
                    id="v4h-status"
                    value={statusFilter}
                    onChange={(event) => {
                      setStatusFilter(event.target.value);
                      setExpanded(false);
                    }}
                  >
                    <option value="all">全部状态（{feed.length}）</option>
                    {statusOptions.map((key) => (
                      <option value={key} key={key}>
                        {statusLabel(key)}（{statusCounts.get(key) ?? 0}）
                      </option>
                    ))}
                  </select>
                </div>
                <div className="v4h-field">
                  <label htmlFor="v4h-source">类型</label>
                  <select
                    id="v4h-source"
                    value={sourceFilter}
                    onChange={(event) => {
                      setSourceFilter(event.target.value as 'all' | Source);
                      setExpanded(false);
                    }}
                  >
                    <option value="all">全部类型（{feed.length}）</option>
                    <option value="research">研究交付（{sourceCounts.research}）</option>
                    <option value="public">公开静态交付（{sourceCounts.public}）</option>
                  </select>
                </div>
                <button
                  type="button"
                  className="v4h-reset"
                  onClick={resetFilters}
                  disabled={!filtered}
                >
                  清除筛选
                </button>
                <p className="v4h-count" role="status">
                  匹配 {visible.length} / 共 {feed.length} 条
                </p>
              </div>

              {indexError && (
                <p className="v4h-note">
                  公开交付索引不可用：公开交付卡片暂无预览链接，统计口径来自
                  <code>v4-showcase.json</code>。
                </p>
              )}

              {visible.length === 0 ? (
                <p className="v4h-empty" role="status">
                  {feed.length === 0
                    ? '两个数据文件里都没有交付记录。这不是筛选造成的：当前导出确实没有交付，页面不补造内容。'
                    : '没有符合当前筛选条件的交付，可点「清除筛选」查看全部记录。'}
                </p>
              ) : (
                <>
                  <div className="v4h-grid">
                    {shown.map((item) => <DeliveryCard item={item} key={item.key} />)}
                  </div>
                  {visible.length > PAGE_SIZE && (
                    <button
                      type="button"
                      className="v4h-more"
                      onClick={() => setExpanded((value) => !value)}
                    >
                      {expanded
                        ? `收起（只看前 ${PAGE_SIZE} 条）`
                        : `显示全部 ${visible.length} 条`}
                    </button>
                  )}
                </>
              )}
            </section>

            <section className="v4h-section" id="boundaries">
              <SectionHead eyebrow="02 / SOURCES & BOUNDARIES" title="数据来源、边界与回滚">
                本页只读两个静态导出文件，不请求后端、不写任何状态；缺失项直接显示缺失，不用推断补齐。
              </SectionHead>

              <div className="v4h-two-col">
                <article className="v4h-panel">
                  <h3>数据来源</h3>
                  <ul className="v4h-sources">
                    <li>
                      <code>spatial/public/v4-showcase.json</code>
                      <span>
                        研究交付、流水线统计、边界
                        {showcase ? `；生成 ${formatWhen(parseWhen(showcase.generated_at))}` : '；未读取'}
                      </span>
                      <b className={showcase ? 'is-ok' : 'is-missing'}>
                        {showcase ? '已读取' : '不可用'}
                      </b>
                    </li>
                    <li>
                      <code>spatial/public/v4-deliveries/index.json</code>
                      <span>
                        公开交付与预览链接
                        {indexFile ? `；生成 ${formatWhen(parseWhen(indexFile.generated_at))}` : '；未读取'}
                      </span>
                      <b className={indexFile ? 'is-ok' : 'is-missing'}>
                        {indexFile ? '已读取' : '不可用'}
                      </b>
                    </li>
                  </ul>
                  <p className="v4h-hint">
                    刷新：
                    <code className="v4h-cmd">python -X utf8 scripts/export_v4_showcase.py</code>
                    <code className="v4h-cmd">python -X utf8 scripts/export_v4_deliveries_public.py</code>
                  </p>
                  {research?.note && <p className="v4h-note">{research.note}</p>}
                  {indexFile?.note && <p className="v4h-note">{indexFile.note}</p>}
                </article>

                <article className="v4h-panel">
                  <h3>边界与回滚</h3>
                  <div className="v4h-facts">
                    <span>实时数据<b>{boundaries?.is_realtime ? '是' : '否'}</b></span>
                    <span>后台生产<b>{boundaries?.production_default || '—'}</b></span>
                    <span>
                      自动发布
                      <b>
                        {boundaries?.auto_publish === true
                          ? '开启'
                          : boundaries?.auto_publish === false ? '关闭' : '未知'}
                      </b>
                    </span>
                    <span>人工审核交付<b>{count(boundaries?.human_reviewed_deliveries)} 条</b></span>
                  </div>
                  <ul className="v4h-notes">
                    <li>本页只读：不发布内容、不修改配置、不替代人工评审。</li>
                    <li>自动检查通过不等于人工审核通过，也不等于发布许可。</li>
                    <li>回滚：<a href={V3_HREF}>?version=3（V3 工作台）</a>；证据：<a href={EVIDENCE_HREF}>?version=4&amp;view=evidence</a>。</li>
                    <li>发布时间缺时区的按 +08:00 解读；时间缺失显示「—」，不推断。</li>
                  </ul>
                </article>
              </div>
            </section>
          </>
        )}
      </main>

      <footer className="v4h-footer">
        <p>V4 交付首页 · 数据来自仓库静态导出，不是线上实时运行状态。</p>
        <p>只读页面：不发布、不修改配置、不替代人工审核；生产默认仍为 V3。</p>
      </footer>
    </div>
  );
}
