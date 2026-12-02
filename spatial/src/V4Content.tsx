import {useEffect,useState} from 'react';
import {v4Api,type V4DeliveryIndex} from './lib/api';
import './v4-deliveries.css';

export type V4Kind='intelligence'|'material'|'creative';

/** 一条 V4 交付内容，按类型挂进对应页面的 Library。 */
export type V4Entry={
 __v4:true;event_id:string;v4Kind:V4Kind;pkg:any;
 signal_id?:string;material_id?:string;creative_id?:string;kind?:string;
 title:string;content:string;payload:any;
 delivery_meta:{event_title:string;created_at:string};
 source_tag:string;created_at:string;
};

export type V4Feed={intelligence:V4Entry[];material:V4Entry[];creative:V4Entry[]};
const empty:V4Feed={intelligence:[],material:[],creative:[]};

const reviewLabels:Record<string,string>={draft:'草稿',needs_review:'待人工审核',approved:'已人工通过'};
const riskLabels:Record<string,string>={independent_fact_check_pending:'独立事实核验待完成',human_approval_pending:'人工审核待完成'};
const reviewLabel=(value?:string)=>reviewLabels[value||'']||value||'草稿';
const riskLabel=(value:string)=>riskLabels[value]||value;
const time=(v?:string)=>v?new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}).format(new Date(v)):'未确认';

const entryId=(eventId:string,kind:V4Kind)=>`v4:${eventId}:${kind}`;

function buildEntries(pkgs:any[]):V4Feed{
 const feed:V4Feed={intelligence:[],material:[],creative:[]};
 for(const pkg of pkgs){
  if(!pkg||pkg.delivery_kind==='signal_card')continue;
  const event=pkg.event||{};
  const created:string=event.published_at||pkg.generated_at||'';
  const passed=!!pkg.checks?.passed;
  const status=pkg.review?.status||pkg.status;
  const source_tag=`${reviewLabel(status)} · ${passed?'自动检查通过':'自动检查待补'}`;
  const base={__v4:true as const,event_id:event.event_id||'',pkg,created_at:created,source_tag,
   delivery_meta:{event_title:event.title||'',created_at:created}};
  if(pkg.intelligence){
   const title=pkg.intelligence.headline||event.title||'未命名情报';
   feed.intelligence.push({...base,v4Kind:'intelligence',signal_id:entryId(event.event_id,'intelligence'),
    title,content:pkg.intelligence.summary||'',
    payload:{title,observed_change:pkg.intelligence.one_line||'',category:'v4_delivery'}});
  }
  if(pkg.material){
   const title=pkg.material.title||event.title||'未命名素材';
   feed.material.push({...base,v4Kind:'material',material_id:entryId(event.event_id,'material'),
    kind:'copy',title,content:pkg.material.draft||'',
    payload:{title,category:'v4_delivery'}});
  }
  if(pkg.growth_creative){
   const title=pkg.growth_creative.title||event.title||'未命名创意';
   feed.creative.push({...base,v4Kind:'creative',creative_id:entryId(event.event_id,'creative'),
    title,content:pkg.growth_creative.copy_draft||'',
    payload:{title,hook:pkg.growth_creative.hook||'',category:'v4_delivery'}});
  }
 }
 return feed;
}

/** 读取 V4 交付索引与全部交付包，按类型拆成可挂进 Library 的条目；失败时静默返回空。 */
export function useV4Deliveries():V4Feed{
 const [feed,setFeed]=useState<V4Feed>(empty);
 useEffect(()=>{
  let live=true;
  void (async()=>{
   try{
    const index:V4DeliveryIndex=await v4Api.deliveries();
    const summaries=index.deliveries||[];
    const pkgs=await Promise.all(summaries.map(item=>v4Api.delivery(item.event_id).catch(()=>null)));
    if(live)setFeed(buildEntries(pkgs.filter(Boolean)));
   }catch{/* V4 交付不可用时保持空列表，不影响 V3 成果浏览 */}
  })();
  return()=>{live=false;};
 },[]);
 return feed;
}

function Facts({facts}:{facts:any[]}){
 if(!facts?.length)return <p className="v4-muted">没有事实记录。</p>;
 return <ul className="v4-facts">{facts.map((fact,index)=>
  <li key={index}><b>{fact.text}</b><span>引文：{fact.quote}</span></li>)}</ul>;
}

export function V4EntryDetail({entry}:{entry:V4Entry}){
 const pkg=entry.pkg;
 const checks=pkg?.checks?.checks||{};
 const values=pkg?.growth_creative;
 return <div className="v4-stack">
  <div>
   {pkg?.event?.url&&<a href={pkg.event.url} target="_blank" rel="noreferrer">{pkg.event.url}</a>}
   <p className="v4-muted">来源：{pkg?.event?.source||'公开来源'}{pkg?.event?.published_at?` · 发布 ${time(pkg.event.published_at)}`:''}</p>
  </div>
  <div className="v4-review-box" role="status">
   <b>审核：{reviewLabel(pkg?.review?.status||pkg?.status)}</b>
   <span>{pkg?.review?.reviewer?`审核人：${pkg.review.reviewer}`:'尚未人工审核'}</span>
   {(pkg?.review?.risks?.length||0)>0&&<span>待处理：{pkg.review.risks.map(riskLabel).join('、')}</span>}
   <span>自动检查通过不等于事实核验或发布许可。</span>
  </div>
  {entry.v4Kind==='intelligence'&&<div className="v4-stack">
   <p className="v4-lede">{pkg?.intelligence?.one_line}</p>
   <p>{pkg?.intelligence?.summary}</p>
   <p><b>为什么与 TapTap 有关（判断，不是事实）</b> {pkg?.intelligence?.why_taptap}</p>
   <p><b>事实与逐字引文</b></p>
   <Facts facts={pkg?.intelligence?.facts||[]}/>
   <p><b>未知</b></p>
   <ul>{(pkg?.intelligence?.unknowns||[]).map((item:string,index:number)=><li key={index}>{item}</li>)}</ul>
   {(pkg?.intelligence?.watch_next?.length||0)>0&&<><p><b>接下来观察</b></p>
    <ul>{pkg.intelligence.watch_next.map((item:string,index:number)=><li key={index}>{item}</li>)}</ul></>}
  </div>}
  {entry.v4Kind==='material'&&<div className="v4-stack">
   <p className="v4-muted">{pkg?.material?.channel}</p>
   <h3>{pkg?.material?.title}</h3>
   <pre className="v4-copy">{pkg?.material?.draft}</pre>
   <p><b>使用边界</b> {pkg?.material?.usage_boundary}</p>
  </div>}
  {entry.v4Kind==='creative'&&<div className="v4-stack">
   <div className="v4-hero"><small>结构参考 · 不是官方规范</small><h3>{values?.title}</h3><p>{values?.hook}</p></div>
   <p><b>建议动作</b> {values?.proposed_action}</p>
   <pre className="v4-copy">{values?.copy_draft}</pre>
   <p><b>使用模式</b> {(values?.used_patterns||[]).join(' / ')||'—'}</p>
   <p><b>前置条件</b></p>
   <ul>{(values?.preconditions||[]).map((item:string,index:number)=><li key={index}>{item}</li>)}</ul>
   {(values?.reference_samples?.length||0)>0&&<><p><b>参考来源（结构，不复制原文）</b></p>
    <ul className="v4-refs">{values.reference_samples.map((item:any)=>
     <li key={item.ref_id}>{item.title||item.ref_id}
      {item.url&&<a href={item.url} target="_blank" rel="noreferrer">打开公开来源 ↗</a>}
      <small>{item.rights_status}</small>
     </li>)}</ul></>}
   <p className="v4-muted">状态：{values?.status}</p>
  </div>}
  <details>
   <summary>质量检查（{pkg?.checks?.passed?'自动检查通过':'自动检查待补'}）</summary>
   <ul className="v4-checks">{Object.entries(checks).map(([name,passed])=>
    <li key={name} className={passed?'ok':'bad'}>{name}：{passed?'通过':'待补'}</li>)}</ul>
   <p className="v4-muted">逐字引文支持不等于语义支持；未做独立事实核验。</p>
  </details>
  <p className="v4-muted">V4 交付包 · {entry.event_id} · 采集 {time(pkg?.event?.published_at)}</p>
 </div>;
}
