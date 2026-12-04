import { useEffect, useState, type ReactNode } from 'react';
import './v4-showcase.css';

type ModuleStatus = 'implemented' | 'partial' | 'gap';

type EvidenceRef = { path: string; label?: string; exists: boolean };

type ShowcaseModule = {
  id: string;
  name: string;
  layer: string;
  responsibility: string;
  status: ModuleStatus;
  status_label?: string;
  progress?: number | null;
  progress_source?: string | null;
  evidence: EvidenceRef[];
  evidence_present?: number;
  evidence_total?: number;
  limits?: string;
};

type KbPackage = {
  kb: string;
  name: string;
  suggested_words: number;
  count: number;
  status: string;
  status_label?: string;
};

type KnowledgeFile = {
  key?: string;
  label?: string;
  path: string;
  exists: boolean;
  records: number;
  parse_errors?: number;
  schemas?: string[];
};

type Knowledge = {
  available: boolean;
  files?: KnowledgeFile[];
  units?: {
    total?: number;
    by_kb?: Record<string, number>;
    by_stage?: Record<string, number>;
    by_domain?: Record<string, number>;
    source_types?: Record<string, number>;
    with_source_url?: number;
    review_date_min?: string | null;
    review_date_max?: string | null;
  };
  packages?: KbPackage[];
  packages_covered?: number;
  packages_total?: number;
  cases?: { total?: number; activity_types?: Record<string, number>; with_public_signals?: number };
  needs?: { total?: number; categories?: Record<string, number>; prevalence_claims?: number };
  notes?: string[];
};

type DeliveryItem = {
  event_id?: string | null;
  title?: string | null;
  kind?: string | null;
  status?: string | null;
  checks_passed?: boolean | null;
  review_status?: string | null;
  review_risks?: string[];
  published_at?: string | null;
};

type DeliveryIndex = {
  path?: string;
  generated_at?: string | null;
  total?: number;
  needs_review?: number;
  checks_passed?: number;
  items?: DeliveryItem[];
  note?: string | null;
};

type ResearchIndex = DeliveryIndex & {
  pipeline_path?: string | null;
  summary?: {
    discovered?: number;
    unique_events?: number;
    processed?: number;
    packs_written?: number;
    facts_verified?: number;
    facts_delivered?: number;
    unknowns_total?: number;
    failed?: number;
    skipped_short?: number;
  } | null;
};

type AbcdArm = {
  id: string;
  label?: string;
  n?: number;
  valid_json_rate?: number;
  stage_match_rate?: number;
  constraints_rate?: number;
  avg_mechanism_terms?: number;
  knowledge_refs_total?: number;
  avg_chars?: number;
};

type AbcdSummary = {
  available?: boolean;
  at?: string;
  model?: string;
  clues?: { available?: number; used?: number; synthetic_used?: number };
  rows?: number;
  arms?: AbcdArm[];
  cost?: { total_yuan?: number; assumption?: string };
  usage?: { total_tokens?: number };
  note?: string;
};

type ShadowGroup = {
  id: string;
  total?: number;
  matched?: number | null;
  comparable_fact_rows?: number;
  avg_facts_v3?: number | null;
  avg_facts_v4?: number | null;
  v4_zero_fact_rows?: number;
  v4_more_facts_rows?: number;
  avg_latency_v3_s?: number | null;
  note?: string;
};

type ShadowSummary = {
  available?: boolean;
  details_available?: boolean;
  pairs_total?: number;
  matched_total?: number;
  production_history_pairs?: number;
  benchmark_pairs?: number;
  v3_same_input_rerun?: boolean | null;
  groups?: ShadowGroup[];
  note?: string;
};

type Proposal = {
  proposal_id?: string;
  kind?: string;
  target?: string;
  rationale?: string;
  expected_metric?: string;
  status?: string;
  guardrails?: string[];
  evidence_count?: number;
};

type AdaptiveSummary = {
  available?: boolean;
  generated_at?: string;
  proposals?: Proposal[];
  failures?: { counts?: Record<string, number> };
  guardrails?: {
    auto_apply?: boolean;
    requires_human_approval?: boolean;
    requires_frozen_comparison?: boolean;
    note?: string;
  };
};

type GateItem = {
  gate_id: string;
  title: string;
  required: boolean;
  status: string;
  reason: string;
  rule?: string;
};

type ReleaseGate = {
  ready_for_release?: boolean;
  blocking_gates?: string[];
  total?: number;
  passed?: number;
  waived?: number;
  failed?: number;
  evidence_generated_at?: string | null;
  gates?: GateItem[];
  note?: string;
};

type Boundaries = {
  is_realtime?: boolean;
  production_default?: string | null;
  auto_publish?: boolean | null;
  human_reviewed_deliveries?: number | null;
  raw_content_in_repo?: boolean | null;
  internal_data?: boolean | null;
  statements?: string[];
};

type Gap = { area: string; kind: string; path: string; detail: string };
type SourceRef = { id: string; path: string; section: string; exists: boolean };

type ShowcaseData = {
  schema?: string;
  generated_at?: string;
  title?: string;
  source?: { kind?: string; note?: string };
  summary?: {
    modules?: { total?: number; implemented?: number; partial?: number; gap?: number };
    knowledge?: {
      units?: number | null;
      cases?: number | null;
      needs?: number | null;
      packages_covered?: number;
      packages_total?: number;
    };
    deliveries?: { public_total?: number | null; research_total?: number | null };
    evaluations?: {
      abcd_rows?: number | null;
      shadow_pairs?: number | null;
      adaptive_proposals?: number | null;
    };
    release_gate?: {
      total?: number | null;
      passed?: number | null;
      failed?: number | null;
      blocking_gates?: string[] | null;
      ready_for_release?: boolean | null;
    };
  };
  modules?: ShowcaseModule[];
  knowledge?: Knowledge;
  deliveries?: { public_index?: DeliveryIndex | null; research?: ResearchIndex | null };
  evaluations?: { abcd?: AbcdSummary | null; shadow?: ShadowSummary | null; adaptive?: AdaptiveSummary | null };
  release_gate?: ReleaseGate | null;
  boundaries?: Boundaries;
  gaps?: Gap[];
  sources?: SourceRef[];
};

const BASE = import.meta.env.BASE_URL.replace(/\/?$/, '/');
const DATA_URL = `${BASE}v4-showcase.json`;
const STATUS_LABELS: Record<string, string> = { implemented: '已实现', partial: '部分', gap: '缺口' };
const REVIEW_LABELS: Record<string, string> = {
  needs_review: '待人工审核',
  draft: '草稿',
  approved: '已人工通过',
  unreviewed: '未审核',
};

function statusLabel(value?: string | null): string {
  if (!value) return '未知';
  return STATUS_LABELS[value] || value;
}

function reviewLabel(value?: string | null): string {
  if (!value) return '未知';
  return REVIEW_LABELS[value] || value;
}

function showNumber(value?: number | null, digits = 0): string {
  return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(digits) : '—';
}

function showPercent(value?: number | null): string {
  return typeof value === 'number' && Number.isFinite(value) ? `${(value * 100).toFixed(1)}%` : '—';
}

function formatTime(value?: string | null): string {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit',
  }).format(date);
}

function statusClass(value?: string | null): string {
  return value === 'implemented' || value === 'partial' || value === 'gap'
    ? `v4s-status-${value}` : 'v4s-status-unknown';
}

function Stat({ label, value, detail }: { label: string; value: string; detail?: string }) {
  return (
    <div className="v4s-stat">
      <span>{label}</span>
      <b>{value}</b>
      {detail && <small>{detail}</small>}
    </div>
  );
}

function SectionHead({ eyebrow, title, children }: {
  eyebrow: string; title: string; children?: ReactNode;
}) {
  return (
    <header className="v4s-section-head">
      <p className="v4s-eyebrow">{eyebrow}</p>
      <h2>{title}</h2>
      {children && <div className="v4s-section-note">{children}</div>}
    </header>
  );
}

function Missing({ name }: { name: string }) {
  return (
    <p className="v4s-empty" role="status">
      {name}数据缺失（对应文件不存在或解析失败）。页面底部 gaps 列出了缺失路径，不补造数据。
    </p>
  );
}

function ModuleCard({ item }: { item: ShowcaseModule }) {
  const progress = typeof item.progress === 'number' ? Math.max(0, Math.min(100, item.progress)) : null;
  return (
    <article className="v4s-module">
      <div className="v4s-module-top">
        <span className="v4s-layer">{item.layer}</span>
        <span className={`v4s-badge ${statusClass(item.status)}`}>
          {item.status_label || statusLabel(item.status)}
        </span>
      </div>
      <h3>{item.name}</h3>
      <p>{item.responsibility}</p>
      {progress !== null && (
        <div className="v4s-progress">
          <div className="v4s-progress-label">
            <span>进度估计</span>
            <b>{progress}%</b>
          </div>
          <div className="v4s-progress-track" role="img"
            aria-label={`${item.name} 进度估计 ${progress}%`}>
            <i style={{ width: `${progress}%` }} />
          </div>
          {item.progress_source && <small>来源：{item.progress_source}</small>}
        </div>
      )}
      <details className="v4s-evidence">
        <summary>仓库证据 {item.evidence_present ?? 0}/{item.evidence_total ?? item.evidence.length}</summary>
        <ul>
          {(item.evidence || []).map((entry) => (
            <li key={entry.path} className={entry.exists ? 'is-ok' : 'is-missing'}>
              <code>{entry.path}</code>
              <span>{entry.exists ? '存在' : '缺失'}</span>
            </li>
          ))}
        </ul>
      </details>
      {item.limits && <p className="v4s-limits"><b>边界</b> {item.limits}</p>}
    </article>
  );
}

export default function V4Showcase() {
  const [data, setData] = useState<ShowcaseData | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    document.title = 'V4.0 展示页 · TapTap V4';
    const controller = new AbortController();
    setLoading(true);
    setError('');
    fetch(DATA_URL, { cache: 'no-store', signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) {
          throw new Error(`读取 v4-showcase.json 失败（HTTP ${response.status}）。`);
        }
        const payload = await response.json() as ShowcaseData;
        if (!payload || typeof payload !== 'object') {
          throw new Error('展示数据不是有效的 JSON 对象。');
        }
        if (payload.schema && payload.schema !== 'v4-showcase-v1.0') {
          throw new Error(`不支持的展示数据版本：${payload.schema}`);
        }
        setData(payload);
      })
      .catch((reason: unknown) => {
        if (reason instanceof DOMException && reason.name === 'AbortError') return;
        if (reason instanceof TypeError) {
          setError('无法读取 v4-showcase.json：文件可能尚未生成，或静态资源不可访问。');
        } else {
          setError(reason instanceof Error ? reason.message : '读取展示数据失败。');
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [reloadKey]);

  const summary = data?.summary;
  const modules = data?.modules;
  const knowledge = data?.knowledge;
  const deliveries = data?.deliveries;
  const evaluations = data?.evaluations;
  const gate = data?.release_gate;
  const boundaries = data?.boundaries;
  const gaps = data?.gaps || [];

  const moduleStats = summary?.modules;
  const gateBlocking = gate?.blocking_gates || [];
  const gapText = gaps.length ? `${gaps.length} 项缺失已标注` : '预期输入齐全';

  return (
    <div className="v4s">
      <header className="v4s-header">
        <a className="v4s-brand" href="?version=4">
          <span className="v4s-brand-mark">V4</span>
          <span>TapTap 情报系统 <small>V4.0 主页</small></span>
        </a>
        <nav aria-label="版本入口">
          <a href="?version=3">V3 工作台</a>
          <a href="?version=2">V2</a>
          <a href="?version=1">V1</a>
        </nav>
      </header>
      <p className="v4s-personal-note" role="note">
        个人项目 · 默认入口 V4 · 机器检查，未人工审核 ·
        <a href="?version=3">V3 回滚</a>
      </p>

      <main className="v4s-main">
        {loading && <p className="v4s-loading" role="status">正在读取 V4 展示数据…</p>}

        {!loading && error && (
          <section className="v4s-error" role="alert">
            <p className="v4s-eyebrow">V4.0 / DATA UNAVAILABLE</p>
            <h1>暂时无法读取展示数据</h1>
            <p>{error}</p>
            <p>
              请在仓库根目录运行 <code>python scripts/export_v4_showcase.py</code> 生成
              <code>spatial/public/v4-showcase.json</code>，然后刷新本页。
            </p>
            <div className="v4s-error-actions">
              <button type="button" onClick={() => setReloadKey((value) => value + 1)}>重试</button>
              <a href="?version=3">返回 V3 工作台</a>
            </div>
          </section>
        )}

        {!loading && !error && data && (
          <>
            <section className="v4s-hero">
              <p className="v4s-eyebrow">V4.0 / REPOSITORY EVIDENCE</p>
              <h1>架构、知识与门禁，在同一页看清</h1>
              <p className="v4s-lede">
                当前网站默认入口：12 个架构模块、知识库、最近交付、评测与门禁都在这一页。
                它是仓库证据快照，不是线上实时状态；内容为机器检查、未人工审核，V3 保留在
                <code>?version=3</code> 可随时回滚。
              </p>
              <div className="v4s-meta">
                <span>生成时间：{formatTime(data.generated_at)}</span>
                <span className="v4s-chip">{gapText}</span>
                <span className="v4s-chip">后台生产：{boundaries?.production_default || '—'}</span>
              </div>
            </section>

            <section className="v4s-stats" aria-label="总览">
              <Stat label="架构模块"
                value={showNumber(moduleStats?.total)}
                detail={`已实现 ${showNumber(moduleStats?.implemented)} · 部分 ${showNumber(moduleStats?.partial)} · 缺口 ${showNumber(moduleStats?.gap)}`} />
              <Stat label="知识单元"
                value={showNumber(summary?.knowledge?.units)}
                detail={`案例 ${showNumber(summary?.knowledge?.cases)} · 需求观察 ${showNumber(summary?.knowledge?.needs)} · 知识包 ${showNumber(summary?.knowledge?.packages_covered)}/${showNumber(summary?.knowledge?.packages_total)}`} />
              <Stat label="公开交付"
                value={showNumber(summary?.deliveries?.public_total)}
                detail={`研究交付 ${showNumber(summary?.deliveries?.research_total)} · 公开待审核 ${showNumber(deliveries?.public_index?.needs_review)} 个`} />
              <Stat label="发布门禁"
                value={gate
                  ? `${showNumber((gate.passed ?? 0) + (gate.waived ?? 0))}/${showNumber(gate.total)}`
                  : '—'}
                detail={gate
                  ? (gate.ready_for_release
                      ? (gate.waived
                          ? `personal 可发布：${gate.passed} 通过 + ${gate.waived} 豁免（G4 未评估）`
                          : '全部通过（仍非发布许可）')
                      : `阻断：${gateBlocking.join('、') || '—'}`)
                  : '门禁证据缺失'} />
            </section>

            <section className="v4s-section" id="modules">
              <SectionHead eyebrow="01 / ARCHITECTURE" title="12 个架构模块">
                状态按「已实现 / 部分 / 缺口」区分；进度估计来自
                <code>docs/V4-里程碑复核.md</code>，证据文件存在性按当前仓库实时检查。
              </SectionHead>
              {!modules?.length ? <Missing name="架构模块" /> : (
                <div className="v4s-module-grid">
                  {modules.map((item) => <ModuleCard item={item} key={item.id} />)}
                </div>
              )}
            </section>

            <section className="v4s-section" id="knowledge">
              <SectionHead eyebrow="02 / KNOWLEDGE" title="业务知识库">
                只统计 <code>business_knowledge/seeds/*.jsonl</code> 的实际记录；
                建议规模来自 V4.05 文档，不等于当前覆盖。
              </SectionHead>
              {!knowledge ? <Missing name="知识库" /> : (
                <>
                  <div className="v4s-mini-stats">
                    <span><b>{showNumber(knowledge.units?.total)}</b> 知识单元</span>
                    <span><b>{showNumber(knowledge.cases?.total)}</b> 运营案例</span>
                    <span><b>{showNumber(knowledge.needs?.total)}</b> 需求观察</span>
                    <span><b>{showNumber(knowledge.packages_covered)}/{showNumber(knowledge.packages_total)}</b> 知识包有内容</span>
                  </div>
                  {!knowledge.packages?.length ? <Missing name="知识包" /> : (
                    <div className="v4s-kb-grid">
                      {knowledge.packages.map((pack) => {
                        const maxCount = Math.max(1, ...(knowledge.packages || []).map((item) => item.count || 0));
                        const width = Math.max(0, Math.min(100, ((pack.count || 0) / maxCount) * 100));
                        return (
                          <div className="v4s-kb" key={pack.kb}>
                            <div className="v4s-kb-head">
                              <span><b>{pack.kb}</b> {pack.name}</span>
                              <span className={`v4s-badge ${statusClass(pack.status)}`}>
                                {pack.status_label || statusLabel(pack.status)}
                              </span>
                            </div>
                            <div className="v4s-kb-bar"><i style={{ width: `${width}%` }} /></div>
                            <small>{pack.count} 条 · 建议规模 {(pack.suggested_words / 10000).toFixed(0)} 万字</small>
                          </div>
                        );
                      })}
                    </div>
                  )}
                  {knowledge.notes?.length ? (
                    <ul className="v4s-notes">
                      {knowledge.notes.map((note) => <li key={note}>{note}</li>)}
                    </ul>
                  ) : null}
                </>
              )}
            </section>

            <section className="v4s-section" id="deliveries">
              <SectionHead eyebrow="03 / DELIVERY" title="最近研究与交付">
                公开交付来自静态导出 <code>spatial/public/v4-deliveries/index.json</code>；
                研究交付来自本地 <code>data/v4/research-deliveries/</code>。两者都不代表已发布。
              </SectionHead>
              <div className="v4s-two-col">
                <article className="v4s-panel">
                  <h3>公开静态交付</h3>
                  {!deliveries?.public_index ? <Missing name="公开交付索引" /> : (
                    <>
                      <p className="v4s-panel-meta">
                        {deliveries.public_index.total ?? 0} 个 · 待审核 {deliveries.public_index.needs_review ?? 0} ·
                        自动检查通过 {deliveries.public_index.checks_passed ?? 0} ·
                        生成 {formatTime(deliveries.public_index.generated_at)}
                      </p>
                      <ul className="v4s-delivery-list">
                        {(deliveries.public_index.items || []).map((item) => (
                          <li key={item.event_id || item.title || 'unknown'}>
                            <div>
                              {item.event_id ? (
                                <a href={`v4-deliveries/${encodeURIComponent(item.event_id)}/preview.html`}>
                                  <b>{item.title || '未命名交付'}</b>
                                </a>
                              ) : <b>{item.title || '未命名交付'}</b>}
                              <small>{item.event_id || '—'} · {formatTime(item.published_at)}</small>
                            </div>
                            <span className={`v4s-badge ${item.checks_passed ? 'v4s-status-implemented' : 'v4s-status-partial'}`}>
                              {reviewLabel(item.review_status || item.status)} · {item.checks_passed ? '自动检查通过' : '检查待补'}
                            </span>
                          </li>
                        ))}
                      </ul>
                      {deliveries.public_index.note && <p className="v4s-note">{deliveries.public_index.note}</p>}
                    </>
                  )}
                </article>

                <article className="v4s-panel">
                  <h3>研究流水线</h3>
                  {!deliveries?.research ? <Missing name="研究交付索引" /> : (
                    <>
                      <p className="v4s-panel-meta">
                        {deliveries.research.total ?? 0} 个交付 · 生成 {formatTime(deliveries.research.generated_at)}
                      </p>
                      {deliveries.research.summary ? (
                        <dl className="v4s-summary-grid">
                          <div><dt>发现线索</dt><dd>{showNumber(deliveries.research.summary.discovered)}</dd></div>
                          <div><dt>唯一事件</dt><dd>{showNumber(deliveries.research.summary.unique_events)}</dd></div>
                          <div><dt>处理事件</dt><dd>{showNumber(deliveries.research.summary.processed)}</dd></div>
                          <div><dt>核验事实</dt><dd>{showNumber(deliveries.research.summary.facts_verified)}</dd></div>
                          <div><dt>进入交付</dt><dd>{showNumber(deliveries.research.summary.facts_delivered)}</dd></div>
                          <div><dt>未知项</dt><dd>{showNumber(deliveries.research.summary.unknowns_total)}</dd></div>
                        </dl>
                      ) : <p className="v4s-note">流水线汇总文件缺失；仅展示交付索引。</p>}
                      <details className="v4s-research-list">
                        <summary>查看研究交付（{deliveries.research.total ?? 0}）</summary>
                        <ul>
                          {(deliveries.research.items || []).map((item) => (
                            <li key={item.event_id || item.title || 'unknown'}>
                              <b>{item.title || '未命名事件'}</b>
                              <span>{reviewLabel(item.review_status || item.status)}</span>
                            </li>
                          ))}
                        </ul>
                      </details>
                    </>
                  )}
                </article>
              </div>
            </section>

            <section className="v4s-section" id="evaluations">
              <SectionHead eyebrow="04 / EVALUATION" title="评测、影子对照与学习提案">
                所有数字都是仓库内评测产物；单次运行、非统计显著，不能替代人工评审或真实运营验证。
              </SectionHead>

              <article className="v4s-panel">
                <h3>A/B/C/D 知识增强对照</h3>
                {!evaluations?.abcd ? <Missing name="A/B/C/D 评测" /> : (
                  <>
                    <p className="v4s-panel-meta">
                      模型 {evaluations.abcd.model || '—'} · 线索 {showNumber(evaluations.abcd.clues?.used)} 条 ·
                      调用 {showNumber(evaluations.abcd.rows)} 行 · 成本 ¥{showNumber(evaluations.abcd.cost?.total_yuan, 4)}
                    </p>
                    <div className="v4s-table-wrap">
                      <table>
                        <caption className="v4s-sr-only">A/B/C/D 四组评测指标</caption>
                        <thead>
                          <tr>
                            <th scope="col">组</th>
                            <th scope="col">样本</th>
                            <th scope="col">合法 JSON</th>
                            <th scope="col">阶段匹配</th>
                            <th scope="col">约束覆盖</th>
                            <th scope="col">知识引用</th>
                            <th scope="col">机制词均值</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(evaluations.abcd.arms || []).map((arm) => (
                            <tr key={arm.id}>
                              <th scope="row">{arm.label || arm.id}</th>
                              <td>{showNumber(arm.n)}</td>
                              <td>{showPercent(arm.valid_json_rate)}</td>
                              <td>{showPercent(arm.stage_match_rate)}</td>
                              <td>{showPercent(arm.constraints_rate)}</td>
                              <td>{showNumber(arm.knowledge_refs_total)}</td>
                              <td>{showNumber(arm.avg_mechanism_terms, 2)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                    {evaluations.abcd.note && <p className="v4s-note">{evaluations.abcd.note}</p>}
                  </>
                )}
              </article>

              <article className="v4s-panel">
                <h3>V3 / V4 影子对照</h3>
                {!evaluations?.shadow ? <Missing name="影子对照" /> : (
                  <>
                    <p className="v4s-panel-meta">
                      共 {showNumber(evaluations.shadow.pairs_total)} 对 · 匹配 {showNumber(evaluations.shadow.matched_total)} ·
                      生产历史 {showNumber(evaluations.shadow.production_history_pairs)} ·
                      benchmark {showNumber(evaluations.shadow.benchmark_pairs)} ·
                      同输入重跑：{evaluations.shadow.v3_same_input_rerun === true
                        ? '有' : evaluations.shadow.v3_same_input_rerun === false ? '无' : '未知'}
                    </p>
                    <div className="v4s-shadow-grid">
                      {(evaluations.shadow.groups || []).map((group) => (
                        <div className="v4s-shadow-card" key={group.id}>
                          <small>{group.id === 'production_history' ? '生产历史对照' : 'V3 benchmark 对照'}</small>
                          <b>{showNumber(group.total)} 对</b>
                          <p>
                            平均事实 V3 {showNumber(group.avg_facts_v3, 2)} → V4 {showNumber(group.avg_facts_v4, 2)}
                          </p>
                          <p>V4 更多事实 {showNumber(group.v4_more_facts_rows)} 对 · 0 事实 {showNumber(group.v4_zero_fact_rows)} 对</p>
                        </div>
                      ))}
                      {!evaluations.shadow.groups?.length && (
                        <p className="v4s-note">详细对照文件缺失，仅保留发布证据中的总计。</p>
                      )}
                    </div>
                    {evaluations.shadow.note && <p className="v4s-note">{evaluations.shadow.note}</p>}
                  </>
                )}
              </article>

              <article className="v4s-panel">
                <h3>Adaptive Learning 提案</h3>
                {!evaluations?.adaptive ? <Missing name="学习提案" /> : (
                  <>
                    <p className="v4s-panel-meta">
                      {evaluations.adaptive.proposals?.length ?? 0} 条提案 · 生成 {formatTime(evaluations.adaptive.generated_at)} ·
                      自动应用：{evaluations.adaptive.guardrails?.auto_apply ? '开启' : '关闭'}
                    </p>
                    {evaluations.adaptive.failures?.counts && (
                      <p className="v4s-panel-meta">
                        失败归类：{Object.entries(evaluations.adaptive.failures.counts)
                          .map(([key, value]) => `${key} ${value}`).join(' · ')}
                      </p>
                    )}
                    <div className="v4s-proposals">
                      {(evaluations.adaptive.proposals || []).map((proposal) => (
                        <article className="v4s-proposal" key={proposal.proposal_id || proposal.target || 'proposal'}>
                          <div className="v4s-proposal-head">
                            <b>{proposal.proposal_id || '未命名提案'}</b>
                            <span>{proposal.status || 'proposed'}</span>
                          </div>
                          <p><b>{proposal.kind || '提案'}</b> · {proposal.target || '—'} · 指标 {proposal.expected_metric || '—'}</p>
                          <p>{proposal.rationale || '无说明'}</p>
                          <small>证据 {proposal.evidence_count ?? 0} 条 · 护栏 {proposal.guardrails?.join(' / ') || '—'}</small>
                        </article>
                      ))}
                    </div>
                    {evaluations.adaptive.guardrails?.note && (
                      <p className="v4s-note">{evaluations.adaptive.guardrails.note}</p>
                    )}
                  </>
                )}
              </article>
            </section>

            <section className="v4s-section" id="gate">
              <SectionHead eyebrow="05 / RELEASE GATE" title="发布门禁（8 项）">
                门禁只读 <code>release/evidence.json</code>；任一 required 门禁未通过即不可发布。
                失败不等于项目失败，只说明缺什么。
              </SectionHead>
              {!gate ? <Missing name="发布门禁" /> : (
                <>
                  <div className={`v4s-gate-banner ${gate.ready_for_release ? 'is-ready' : 'is-blocked'}`}>
                    <b>{gate.ready_for_release
                      ? (gate.waived ? `可发布（personal）：${gate.waived} 项豁免` : '门禁全部通过（仅为发布候选）')
                      : '当前结论：不可发布'}</b>
                    <span>
                      {gate.ready_for_release
                        ? (gate.waived
                            ? 'G4 真人评审按 personal 口径豁免，保留未评估记录；企业生产发布仍需完成。'
                            : '门禁通过不等于质量结论、人工审批或业务有效。')
                        : `阻断门禁：${gateBlocking.join('、') || '—'}。门禁未通过不表示项目失败。`}
                    </span>
                    <small>证据生成时间：{formatTime(gate.evidence_generated_at)}</small>
                  </div>
                  <div className="v4s-table-wrap">
                    <table>
                      <caption className="v4s-sr-only">发布门禁 8 项</caption>
                      <thead>
                        <tr>
                          <th scope="col">门禁</th>
                          <th scope="col">要求</th>
                          <th scope="col">状态</th>
                          <th scope="col">依据</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(gate.gates || []).map((item) => (
                          <tr key={item.gate_id} className={['pass', 'waived'].includes(item.status) ? 'is-pass' : 'is-fail'}>
                            <th scope="row">{item.gate_id} {item.title}</th>
                            <td><code>{item.rule || '—'}</code></td>
                            <td><span className={`v4s-badge ${item.status === 'pass' ? 'v4s-status-implemented' : item.status === 'waived' ? 'v4s-status-partial' : 'v4s-status-gap'}`}>
                              {item.status === 'pass' ? '通过' : item.status === 'waived' ? '豁免（未评估）' : '未通过'}
                            </span></td>
                            <td>{item.reason}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {gate.note && <p className="v4s-note">{gate.note}</p>}
                </>
              )}
            </section>

            <section className="v4s-section" id="boundaries">
              <SectionHead eyebrow="06 / BOUNDARIES" title="数据边界与缺口">
                展示的是仓库证据，不是线上实时数据；缺失项明确列出，不用推断补齐。
              </SectionHead>
              <div className="v4s-two-col">
                <article className="v4s-panel">
                  <h3>边界声明</h3>
                  <div className="v4s-facts">
                    <span>实时状态<b>{boundaries?.is_realtime ? '是' : '否'}</b></span>
                    <span>生产默认<b>{boundaries?.production_default || '—'}</b></span>
                    <span>自动发布<b>{boundaries?.auto_publish === true ? '开启' : boundaries?.auto_publish === false ? '关闭' : '未知'}</b></span>
                    <span>人工评审<b>{showNumber(boundaries?.human_reviewed_deliveries)} 条</b></span>
                  </div>
                  {boundaries?.statements?.length ? (
                    <ul className="v4s-notes">
                      {boundaries.statements.map((statement) => <li key={statement}>{statement}</li>)}
                    </ul>
                  ) : <p className="v4s-note">边界声明缺失。</p>}
                </article>

                <article className="v4s-panel">
                  <h3>缺失输入（{gaps.length}）</h3>
                  {gaps.length === 0 ? (
                    <p className="v4s-note">当前生成时所有预期输入文件均存在；这不等于内容已被业务验收。</p>
                  ) : (
                    <ul className="v4s-gaps">
                      {gaps.map((gap) => (
                        <li key={`${gap.area}:${gap.path}:${gap.kind}`}>
                          <code>{gap.path}</code>
                          <span>{gap.area} · {gap.kind}</span>
                          <small>{gap.detail}</small>
                        </li>
                      ))}
                    </ul>
                  )}
                </article>
              </div>

              <article className="v4s-panel">
                <h3>数据来源</h3>
                <ul className="v4s-sources">
                  {(data.sources || []).map((source) => (
                    <li key={source.id} className={source.exists ? 'is-ok' : 'is-missing'}>
                      <code>{source.path}</code>
                      <span>{source.section}</span>
                      <b>{source.exists ? '存在' : '缺失'}</b>
                    </li>
                  ))}
                </ul>
              </article>
            </section>
          </>
        )}
      </main>

      <footer className="v4s-footer">
        <p>V4.0 展示页 · 数据来自仓库证据快照，不是线上实时运行状态。</p>
        <p>
          刷新：<code>python scripts/export_v4_showcase.py</code>
          {' · '}校验：<code>python scripts/export_v4_showcase.py --check</code>
          {' · '}生产默认仍为 V3；本页不发布、不修改配置。
        </p>
      </footer>
    </div>
  );
}
