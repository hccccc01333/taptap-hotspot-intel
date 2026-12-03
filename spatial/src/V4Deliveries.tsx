import { useEffect, useRef, useState, type FormEvent } from 'react';
import { api, isDemoMode, isPublicResults, v4Api, type V4DeliveryIndex, type V4DeliverySummary } from './lib/api';
import './v4-deliveries.css';

type Package = any;
type Tab = 'signal' | 'intelligence' | 'material' | 'creative' | 'checks';

const labels: Record<Tab, string> = {
  signal: '信号卡', intelligence: '情报', material: '素材', creative: '增长创意', checks: '质量检查',
};
const reviewLabels: Record<string, string> = {
  draft: '草稿', needs_review: '待人工审核', approved: '已人工通过',
};
const riskLabels: Record<string, string> = {
  independent_fact_check_pending: '独立事实核验待完成',
  human_approval_pending: '人工审核待完成',
  signal_only_not_fact_pack: '仅信号卡，不是事件事实包',
  publication_not_authorized: '未获发布许可',
};
function reviewLabel(value?: string) { return reviewLabels[value || ''] || value || '草稿'; }
function riskLabel(value: string) { return riskLabels[value] || value; }

function FactList({ facts }: { facts: any[] }) {
  if (!facts?.length) return <p className="v4-muted">没有事实记录。</p>;
  return <ul className="v4-facts">{facts.map((fact, index) => (
    <li key={index}><b>{fact.text}</b><span>引文：{fact.quote}</span></li>
  ))}</ul>;
}

function Creative({ value }: { value: any }) {
  if (!value) return <p className="v4-muted">没有增长创意。</p>;
  return <div className="v4-stack">
    <div className="v4-hero"><small>结构参考 · 不是官方规范</small><h3>{value.title}</h3><p>{value.hook}</p></div>
    <p><b>建议动作</b> {value.proposed_action}</p>
    <pre className="v4-copy">{value.copy_draft}</pre>
    <p><b>使用模式</b> {(value.used_patterns || []).join(' / ') || '—'}</p>
    <p><b>前置条件</b></p>
    <ul>{(value.preconditions || []).map((item: string, index: number) => <li key={index}>{item}</li>)}</ul>
    {value.reference_samples?.length > 0 && <>
      <p><b>参考来源（结构，不复制原文）</b></p>
      <ul className="v4-refs">{value.reference_samples.map((item: any) => (
        <li key={item.ref_id}>{item.title || item.ref_id}
          {item.url && <a href={item.url} target="_blank" rel="noreferrer">打开公开来源 ↗</a>}
          <small>{item.rights_status}</small>
        </li>
      ))}</ul>
    </>}
    <p className="v4-muted">状态：{value.status}</p>
  </div>;
}

function SignalCard({ value }: { value: any }) {
  if (!value) return <p className="v4-muted">没有信号卡。</p>;
  return <div className="v4-stack v4-signal">
    <div className="v4-hero">
      <small>短帖信号卡 · 不是事件事实包</small>
      <h3>作者原话（逐字摘录）</h3>
      <blockquote>{value.quote}</blockquote>
    </div>
    <dl className="v4-signal-meta">
      <dt>来源</dt><dd>{value.source_url}</dd>
      <dt>发布时间</dt><dd>{value.published_at || '未知'}</dd>
      <dt>取证时间</dt><dd>{value.observed_at || '未知'}</dd>
      <dt>页面版本</dt><dd>{value.page_version || '未知'}</dd>
      <dt>证据定位</dt><dd>{value.capture_id || '未知'}</dd>
    </dl>
    <p><b>未知与边界</b></p>
    <ul>{(value.unknowns || []).map((item: string, index: number) => <li key={index}>{item}</li>)}</ul>
    <p className="v4-signal-boundary">未发布。该卡不生成事实、不推断社区多数意见、不形成素材或增长创意，也不构成发布许可。</p>
  </div>;
}

export default function V4Deliveries() {
  const [index, setIndex] = useState<V4DeliveryIndex | null>(null);
  const [error, setError] = useState('');
  const [selected, setSelected] = useState<V4DeliverySummary | null>(null);
  const [pkg, setPkg] = useState<Package | null>(null);
  const [loading, setLoading] = useState(false);
  const [tab, setTab] = useState<Tab>('intelligence');
  const [viewer, setViewer] = useState<{ actor: string; role: string } | null>(null);
  const [reviewStatus, setReviewStatus] = useState<'needs_review' | 'approved'>('needs_review');
  const [reviewNote, setReviewNote] = useState('');
  const [reviewError, setReviewError] = useState('');
  const [reviewSuccess, setReviewSuccess] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const openRequest = useRef(0);
  const openController = useRef<AbortController | null>(null);

  useEffect(() => {
    let live = true;
    void v4Api.deliveries().then((data) => { if (live) setIndex(data); })
      .catch((reason) => { if (live) setError(reason instanceof Error ? reason.message : '读取 V4 交付失败'); });
    return () => { live = false; };
  }, []);

  useEffect(() => {
    let live = true;
    if (!isPublicResults && !isDemoMode) {
      void api.me().then((user) => { if (live) setViewer(user); })
        .catch(() => { if (live) setViewer(null); });
    }
    return () => { live = false; };
  }, []);

  useEffect(() => () => {
    openRequest.current += 1;
    openController.current?.abort();
  }, []);

  async function open(item: V4DeliverySummary) {
    const requestId = ++openRequest.current;
    openController.current?.abort();
    const controller = new AbortController();
    openController.current = controller;
    setSelected(item); setPkg(null); setError(''); setReviewSuccess('');
    setLoading(true); setTab('intelligence');
    try {
      const next = await v4Api.delivery(item.event_id, controller.signal);
      if (requestId !== openRequest.current) return;
      setPkg(next);
      setTab(next?.delivery_kind === 'signal_card' ? 'signal' : 'intelligence');
    } catch (reason) {
      if (reason instanceof DOMException && reason.name === 'AbortError') return;
      if (requestId === openRequest.current) {
        setError(reason instanceof Error ? reason.message : '读取交付包失败');
      }
    } finally {
      if (requestId === openRequest.current) setLoading(false);
    }
  }

  const canReview = !isPublicResults && !isDemoMode
    && !!viewer && ['reviewer', 'admin'].includes(viewer.role);

  function openReview() {
    if (!pkg || !canReview) return;
    setReviewStatus('needs_review');
    setReviewNote('');
    setReviewError('');
    setReviewSuccess('');
    dialogRef.current?.showModal();
  }

  function closeReview() {
    if (submitting) return;
    dialogRef.current?.close();
  }

  async function submitReview(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selected || !pkg || submitting) return;
    const expectedHash = pkg.review?.content_hash;
    if (!expectedHash) {
      setReviewError('当前交付缺少内容指纹，请刷新后重试。');
      return;
    }
    setSubmitting(true);
    setReviewError('');
    try {
      const result = await v4Api.review(selected.event_id, {
        status: reviewStatus, note: reviewNote.trim(), expected_hash: expectedHash,
      });
      setPkg(result.delivery);
      setIndex((current) => current ? {
        ...current,
        deliveries: current.deliveries.map((item) => item.event_id === selected.event_id ? {
          ...item,
          status: result.delivery.status,
          review_status: result.delivery.review?.status || result.delivery.status,
          review_risks: result.delivery.review?.risks || [],
        } : item),
      } : current);
      setReviewSuccess(`审核已保存：${reviewLabel(result.delivery.review?.status)}。`);
      dialogRef.current?.close();
    } catch (reason) {
      setReviewError(reason instanceof Error ? reason.message : '提交审核失败');
    } finally {
      setSubmitting(false);
    }
  }

  const checks = pkg?.checks?.checks || {};
  const availableTabs: Tab[] = pkg?.delivery_kind === 'signal_card'
    ? ['signal', 'checks']
    : ['intelligence', 'material', 'creative', 'checks'];
  return <section className="v4-deliveries">
    <div className="v4-head">
      <div>
        <p className="v2-eyebrow">V4 DELIVERY / SHARED FRONTEND</p>
        <h2>V4 交付包</h2>
        <p className="v2-muted">三类型成果与短帖信号卡分开展示。自动检查不等于人工审核；信号卡不是事件事实包，审核记录可追溯。</p>
      </div>
      <span className="v4-badge">{index?.deliveries?.length ?? 0} 个交付</span>
    </div>
    {error && <p className="v2-error" role="alert">{error}</p>}
    {reviewSuccess && <p className="v4-success" role="status">{reviewSuccess}</p>}
    <div className="v4-grid">
      <div className="v4-list">
        {!index && !error && <p className="v4-muted">正在读取交付索引…</p>}
        {index?.deliveries?.length === 0 && <p className="v4-muted">{index.note || '暂无 V4 交付。'}</p>}
        {index?.deliveries?.map((item) => <button key={item.event_id}
          className={'v4-item' + (selected?.event_id === item.event_id ? ' active' : '')}
          onClick={() => void open(item)}>
          <small>{item.event_id}</small>
          <b>{item.title || '未命名事件'}</b>
          <span className="v4-kind">{item.kind === 'signal_card' ? '短帖信号卡' : '三类型交付'}</span>
          <span className={'v4-review v4-review-' + (item.review_status || item.status)}>
            {reviewLabel(item.review_status || item.status)} · {item.checks_passed ? '自动检查通过' : '自动检查待补'}
          </span>
          {(item.review_risks?.length || 0) > 0 && <small>风险：{item.review_risks!.map(riskLabel).join('、')}</small>}
        </button>)}
      </div>
      <article className="v4-detail">
        {!selected && <p className="v4-muted">选择左侧交付包查看三类型成果。</p>}
        {selected && loading && <p className="v4-muted">正在读取交付包…</p>}
        {pkg && <>
          <header className="v4-detail-head">
            <small>{pkg.event?.url}</small>
            <h3>{pkg.event?.title}</h3>
            <p className="v4-muted">状态：{reviewLabel(pkg.review?.status || pkg.status)} · 来源：{pkg.event?.source || '公开来源'}</p>
            <div className="v4-review-box" role="status">
              <b>审核：{reviewLabel(pkg.review?.status || pkg.status)}</b>
              <span>{pkg.review?.reviewer ? `审核人：${pkg.review.reviewer}` : '尚未人工审核'}</span>
              {pkg.review?.reviewed_at && <span>审核时间：{pkg.review.reviewed_at}</span>}
              {pkg.review?.note && <span>{pkg.review.note}</span>}
              {(pkg.review?.risks?.length || 0) > 0 && <span>待处理：{pkg.review.risks.map(riskLabel).join('、')}</span>}
            </div>
            <div className="v4-review-actions">
              {canReview
                ? <button type="button" className="v4-primary" onClick={openReview}>人工审核</button>
                : <span className="v4-muted">{isPublicResults || isDemoMode
                  ? '当前页面只读；人工审核请连接登录后端。'
                  : '当前账号没有人工审核权限。'}</span>}
            </div>
            {pkg.evidence?.acquisition && <p className="v4-muted">
              取证：{pkg.evidence.acquisition.policy || 'unknown'} · {pkg.evidence.acquisition.page_version || pkg.evidence.acquisition.page_versions?.[0] || '无页面版本'}
            </p>}
          </header>
          <nav className="v4-tabs" aria-label="交付视图">
            {availableTabs.map((key) =>
              <button key={key} type="button" className={tab === key ? 'active' : ''}
                aria-pressed={tab === key} onClick={() => setTab(key)}>{labels[key]}</button>)}
          </nav>
          {tab === 'signal' && <SignalCard value={pkg.signal_card}/>}
          {tab === 'intelligence' && <div className="v4-stack">
            <p className="v4-lede">{pkg.intelligence?.one_line}</p>
            <p>{pkg.intelligence?.summary}</p>
            <p><b>为什么与 TapTap 有关（判断，不是事实）</b> {pkg.intelligence?.why_taptap}</p>
            <FactList facts={pkg.intelligence?.facts || []}/>
            <p><b>未知</b></p>
            <ul>{(pkg.intelligence?.unknowns || []).map((item: string, index: number) => <li key={index}>{item}</li>)}</ul>
          </div>}
          {tab === 'material' && <div className="v4-stack">
            <p className="v4-muted">{pkg.material?.channel}</p>
            <h3>{pkg.material?.title}</h3>
            <pre className="v4-copy">{pkg.material?.draft}</pre>
            <p><b>使用边界</b> {pkg.material?.usage_boundary}</p>
          </div>}
          {tab === 'creative' && <Creative value={pkg.growth_creative}/>}
          {tab === 'checks' && <div className="v4-stack">
            <ul className="v4-checks">{Object.entries(checks).map(([name, passed]) =>
              <li key={name} className={passed ? 'ok' : 'bad'}>{name}：{passed ? '通过' : '待补'}</li>)}</ul>
            <p className="v4-muted">逐字引文支持不等于语义支持；未做独立事实核验。</p>
          </div>}
        </>}
      </article>
    </div>
    <dialog ref={dialogRef} className="v4-review-dialog" aria-labelledby="v4-review-title"
      onCancel={(event) => { if (submitting) event.preventDefault(); }}>
      <h1 id="v4-review-title">人工审核</h1>
      <p className="v4-muted">{selected?.title}</p>
      <p>{pkg?.delivery_kind === 'signal_card'
        ? '信号卡审核只确认逐字摘录与边界，不代表升级为事件事实包或获得发布许可。'
        : '自动检查通过不等于事实核验或发布许可。'}请记录本次人工判断与依据。</p>
      <form onSubmit={(event) => void submitReview(event)}>
        <label htmlFor="v4-review-status">审核结论</label>
        <select id="v4-review-status" value={reviewStatus} disabled={submitting}
          onChange={(event) => setReviewStatus(event.target.value as 'needs_review' | 'approved')}>
          <option value="needs_review">退回待核验</option>
          <option value="approved" disabled={!pkg?.checks?.passed}>确认通过</option>
        </select>
        {!pkg?.checks?.passed && <p className="v4-muted">自动检查未通过，不能确认通过。</p>}
        <label htmlFor="v4-review-note">审核说明</label>
        <textarea id="v4-review-note" value={reviewNote} required maxLength={2000}
          disabled={submitting} aria-describedby="v4-review-note-hint"
          onChange={(event) => setReviewNote(event.target.value)}
          placeholder="记录已核对的范围、仍存疑的信息或退回原因"/>
        <p id="v4-review-note-hint" className="v4-muted">必填，最多 2000 字；审核人取当前登录账号。</p>
        {reviewError && <p className="v2-error" role="alert">{reviewError}</p>}
        {submitting && <p className="v4-muted" role="status">正在保存审核，请稍候。</p>}
        <div className="v4-dialog-actions">
          <button type="button" onClick={closeReview} disabled={submitting} autoFocus>取消</button>
          <button type="submit" className="v4-primary" disabled={submitting || !reviewNote.trim()}>
            {submitting ? '正在保存…' : '提交审核'}
          </button>
        </div>
      </form>
    </dialog>
  </section>;
}
