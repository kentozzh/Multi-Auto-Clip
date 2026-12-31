"use strict";
const $=id=>document.getElementById(id), escapeText=v=>String(v??"").replace(/[&<>"']/g,x=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[x]));
const e=escapeText,mb=n=>(n/1e6).toFixed(2)+" MB",combo=n=>[1,2,3].reduce((v,i)=>v+Math.max(n-i,0),0);
let tab="files",files=[],manual=false,key="",current=null,list=[],busy=false,online={},generation=0;
const stagedInputs={};
const note=t=>{$("notice").hidden=!t;$("notice").textContent=t};
const label={"未知":"未知",waiting:"待分发",active:"处理中",resource:"等待资源",delayed:"等待调度",blocked:"待恢复",unknown:"提交待核实",sending:"提交中",isolated:"已隔离",paused:"暂停",done:"已结束",rejected:"提交被拒",queued:"排队",succeeded:"成功",running:"运行中",no_suitable_clip:"无合适片段",processing_failed:"处理失败",rejected_input:"素材不合格",ready:"就绪",failed:"失败",enhanced:"增强",fallback:"回退",base:"基础",highlight:"独立高光",prefixed:"高光＋完整起始集"};
async function api(url,method="GET",data){
 const raw=data instanceof Blob||typeof data==="string";
 const res=await fetch("/api/"+url,{method,headers:{"X-Workbench":"1",...(!raw&&data?{"Content-Type":"application/json"}:{})},body:raw?data:JSON.stringify(data)});
 const v=await res.json().catch(()=>({}));if(!res.ok)throw Error(v.detail||"请求失败 "+res.status);return v
}
async function run(fn){
 if(busy)return;busy=true;note("");
 try{await fn()}catch(err){note(err.message)}finally{busy=false;await refresh()}
}
let page=1, total=0, refreshId=0, timer, searchTimer;
const pageSize=20;
let lastTaskMarkup="";
const dayFormat=new Intl.DateTimeFormat("zh-CN",{year:"numeric",month:"long",day:"numeric"});
const weekdayFormat=new Intl.DateTimeFormat("zh-CN",{weekday:"short"});
const timeFormat=new Intl.DateTimeFormat("zh-CN",{hour:"2-digit",minute:"2-digit",hourCycle:"h23"});
function drawList(){
 $("total").textContent=total;
 $("pager").hidden=total<=pageSize;
 $("back").disabled=page===1;
 $("more").disabled=page*pageSize>=total;
 $("page").textContent=page+" / "+Math.max(1,Math.ceil(total/pageSize));
 let previousDay="";
 const markup=list.map(r=>{
  const created=new Date(r.created*1000),day=dayFormat.format(created);
  const heading=day===previousDay?"":'<h3 class="task-day">'+day+'　'+weekdayFormat.format(created)+'</h3>';
  previousDay=day;
  const state=r.status==="全部交付"?"complete":r.status==="部分交付"?"partial":"";
  const sides=Object.entries(r.sides).map(([side,v])=>e(side.toUpperCase()+" "+(label[v]||v))).join(" / ");
  return heading+'<button type="button" data-key="'+r.id+'" class="'+(r.id===key?'chosen':'')+'" aria-current="'+(r.id===key)+'">'+
    '<span class="task-name"><b>'+e(r.title)+'</b><time title="创建时间">'+timeFormat.format(created)+'</time></span>'+
    '<small><span>第 '+r.first+'–'+(r.first+r.count-1)+' 集</span><span>'+r.ready+' 个文件</span></small>'+
    (r.timing?'<small>执行耗时 '+elapsed(r.timing,r.status)+'</small>':'')+
    '<small><span class="outcome '+state+'">'+e(r.display_status||r.status)+'</span>'+sides+'</small></button>'
 }).join("")||'<p>暂无匹配任务</p>';
 if(markup===lastTaskMarkup)return;
 const tasks=$("tasks");
 const focused=tasks.contains(document.activeElement) && document.activeElement.dataset.key;
 tasks.innerHTML=markup;
 updateTimers();
 lastTaskMarkup=markup;
 if(focused){
  const replacement=Array.from(tasks.children).find(row=>row.dataset.key===focused);
  (replacement||$("search")).focus({preventScroll:true})
 }
}
function tracking(){
 return current?.latest.some(a=>["waiting","sending","active","delayed","resource","paused","blocked"].includes(a.state))
}
async function refresh(){
 clearTimeout(timer);
 const request=++refreshId, view=generation;
 let delay=3000;
 try{
  const result=await api("tasks?"+new URLSearchParams({page,limit:pageSize,q:$("search").value}));
  if(request!==refreshId)return;
  if(!result.items.length&&page>1){page=Math.max(1,Math.ceil(result.total/pageSize));return refresh()}
  list=result.items;total=result.total;drawList();
  if(!result.active&&!tracking())delay=30000;
  if(key&&!busy&&!playing&&!$("reuseTitle")?.closest("details").open&&view===generation&&(tracking()||(current?.library?.closed&&!current.library.released))){
   const x=await api("task/"+key+"?compact=true");
   if(request===refreshId&&view===generation&&!busy&&!playing&&!$("reuseTitle")?.closest("details").open&&JSON.stringify(x)!==JSON.stringify(current))show(x)
  }
 }catch{if(request===refreshId)note("连接中断，保留最近进度。恢复连接后自动查询。")}
 finally{if(request===refreshId)timer=setTimeout(refresh,delay)}
}
$("back").onclick=()=>{if(page>1){page--;refresh()}};
$("more").onclick=()=>{if(page*pageSize<total){page++;refresh()}};
function order(){
 $("order").innerHTML=tab==="files"&&files.length?'<table>'+files.map((f,i)=>'<tr><td>'+(+$("first").value+i)+'</td><td>'+e(f.name)+'</td><td>'+mb(f.size)+'</td><td><button type="button" aria-label="上移第 '+(i+1)+' 个文件" data-move="'+i+'" data-dir="-1">↑</button><button type="button" aria-label="下移第 '+(i+1)+' 个文件" data-move="'+i+'" data-dir="1">↓</button></td></tr>').join("")+'</table>':"";
 $("size").textContent=tab==="files"?files.length+" 集　"+mb(files.reduce((n,f)=>n+f.size,0)):"按清单接收"
}
function reset(){key="";current=null;generation++;$("import").hidden=false;$("detail").hidden=true;note("");drawList()}
$("import").addEventListener("input",()=>{delete stagedInputs[tab]});
function clearDraftInputs(intake){
 const source=Object.keys(stagedInputs).find(t=>stagedInputs[t]===intake);
 if(!source)return;
 delete stagedInputs[source];
 if(source==="files"){files=[];manual=false;$("media").value=""}
 if(source==="links"){$("addresses").value="";$("txt").value=""}
 if(source==="sheet")$("xlsx").value="";
 if(tab===source&&source!=="sheet"){$("title").value="";$("first").value=1}
 order()
}
$("new").onclick=()=>{
 reset();
 if(narrow.matches)$("queue").open=false;
 window.scrollTo(0,0)
};
$("search").oninput=()=>{
 clearTimeout(searchTimer);clearTimeout(timer);refreshId++;page=1;
 searchTimer=setTimeout(refresh,200)
};
$("tasks").onclick=ev=>{const id=ev.target.closest("button")?.dataset.key;if(id)run(async()=>{
 const task=await api("task/"+id+"?compact=true");
 show(task);
 if(narrow.matches)$("queue").open=false;
 window.scrollTo(0,0)
})};
$("tabs").onclick=ev=>{
 const button=ev.target.closest("button[data-tab]");
 if(!button)return;
 tab=button.dataset.tab;
 for(const b of $("tabs").children){
  const active=b.dataset.tab===tab;
  b.classList.toggle("on",active);
  b.setAttribute("aria-pressed",String(active));
  $(b.dataset.tab).hidden=!active
 }
 $("naming").hidden=tab==="sheet";
 order()
};
$("media").onchange=()=>{files=[...$("media").files].sort((a,b)=>a.name.localeCompare(b.name,"zh",{numeric:true}));manual=false;order();if(files.length)$("title").value=files[0].name.replace(/[\s_-]*(?:第|ep?)?\d+集?\.(mp4|mov)$/i,"")||"新剧"};
$("txt").onchange=async()=>{$("addresses").value=await $("txt").files[0].text()};
$("first").oninput=order;
$("order").onclick=ev=>{const b=ev.target.dataset,i=+b.move,j=i+(+b.dir);if(files[j]){[files[i],files[j]]=[files[j],files[i]];manual=true;order()}};
async function stage(r,local=[]){
 const p=r.plan;
 for(const [i,ep] of p.episodes.entries()){
  if(r.received.includes(ep.episode_index))continue;
  note(p.title+"　接收 "+(i+1)+" / "+p.episodes.length+"　"+ep.name);
  const f=local[i];if(p.source==="files"&&f?.name!==ep.name)throw Error("请核对文件顺序");
  await api(r.id+"/episode/"+ep.episode_index,"PUT",f||"")
 }
 return api(r.id+"/seal","POST")
}
$("stage").onclick=()=>run(async()=>{
 let tasks=[],warnings=[];
 if(tab==="sheet"){
  if(!$("xlsx").files.length)throw Error("请选择 XLSX");
  const data=await api("sheet","POST",$("xlsx").files[0]);tasks=data.tasks;warnings=Object.entries(data.errors).map(([k,v])=>k+"　"+v)
 }else{
  if(tab==="files"&&files.some(f=>!f.size||f.size>500000000))throw Error("文件为空或超过 500 MB");
  tasks=[await api("new","POST",{title:$("title").value,first:+$("first").value,names:tab==="files"?files.map(f=>f.name):[],links:tab==="links"?$("addresses").value:"",manual})]
 }
 if(tasks.length)stagedInputs[tab]=tasks[0].intake;
 for(const r of tasks){try{show(await stage(r,tab==="files"?files:[]))}catch(err){warnings.push(r.plan.title+"　"+err.message);show(await api("task/"+r.id))}}
 note(warnings.join(" / "))
});
function applyFilters(){
 if(!$("bySide"))return;
 const side=$("bySide").value,attempt=$("byAttempt").value,variant=$("byVersion").value;
 for(const article of document.querySelectorAll("#detail article")){
  const rows=[...article.querySelectorAll("[data-version]")];
  for(const row of rows)row.hidden=!!variant&&row.dataset.version!==variant;
  for(const b of article.querySelectorAll("[data-variant]"))b.hidden=!!variant&&b.dataset.variant!==variant;
  article.hidden=(!!side&&article.dataset.side!==side)||(!!attempt&&article.dataset.attempt!==attempt)||(!!variant&&!rows.some(row=>!row.hidden))
 }
}
function show(r){
 const filters=r.id===current?.id?["bySide","byAttempt","byVersion"].map(id=>$(id)?.value||""):[];
 const scrolls=r.id===current?.id?[...document.querySelectorAll("#detail .scroll")].map(x=>[x.scrollLeft,x.scrollTop]):[];
 const expanded=r.id===current?.id&&$("detail").querySelector("details")?.open;
 current=r;key=r.id;generation++;$("import").hidden=true;$("detail").hidden=false;
 const p=r.plan,n=p.episodes.length,chosen=r.choice;
 let html='<div class="line"><h1 class="wide">'+e(p.title)+'</h1>'+
   (r.sealed&&!chosen?'<button type="button" data-cancel>取消任务</button>':
    '<span class="phase">'+(chosen?'交付':'导入')+'</span>')+'</div>'+
   '<p>第 '+p.first+'–'+(p.first+n-1)+' 集　'+n+' 集　'+(p.bytes?mb(p.bytes):r.received.length+' 集已接收')+'　'+e(r.display_status||r.status)+'</p>';
 html+='<details class="sheet" '+(!r.sealed?'open':'')+'><summary>集序与母本　'+e(p.fingerprint?.slice(0,16))+'</summary><div class="scroll"><table><tr><th>集号</th><th>文件</th><th>大小</th><th>时长</th></tr>'+p.episodes.map(x=>'<tr><td>'+x.episode_index+'</td><td>'+e(x.name)+'</td><td>'+(x.size?mb(x.size):r.received.includes(x.episode_index)?"已接收":'<button type="button" data-fill="'+x.episode_index+'">补传</button>')+'</td><td>'+(x.duration?x.duration.toFixed(1)+' 秒':'—')+'</td></tr>').join("")+'</table></div></details>';
 for(const v of [...r.issues,...(p.warnings||[])])html+='<p class="warn">'+e(v)+'</p>';
 if(r.library?.closed){
   html+='<p class="sub">'+(r.library.released?'工作台原片已清理。':'正在清理工作台原片。')+' 成片保存在 output，重做需重新导入原片。</p>';
   if(r.library.analysis_expired)html+='<p class="sub">详细分析已超过 30 天保留期，仍可预览成片和复查交付。</p>';
 }else if(r.library&&r.sealed&&!p.focus){
   const s=r.library;
   html+='<details class="sheet"><summary>历史素材复用　'+(s.quarantined?'已隔离':'选择集数建立新任务')+'</summary><p>已复用 '+mb(s.linked_bytes)+'　探测命中 '+s.probe_hits+' 次　节省公网下载 '+mb(s.public_bytes_saved)+'</p>';
   if(!s.quarantined)html+='<p>选用连续集数建立独立任务。批次结束后将清理工作台原片，确认前不计费。</p><div class="line"><label class="wide">剧名<input id="reuseTitle" value="'+e(p.title)+'"></label><label>从第<input type="number" id="reuseFirst" value="'+p.first+'"></label><label>至第<input type="number" id="reuseLast" value="'+(p.first+n-1)+'"></label><button type="button" data-reuse>复用并预览</button></div>';
   html+='</details>'
 }
 if(!r.sealed){html+='<button type="button" data-seal>核验并封存</button>'}
 else if(!chosen&&p.focus){
   const f=p.focus,a=f.side==="a";
   html+='<section class="sheet"><h2>单条重做　'+e(focusTitle(f))+'</h2><p>'+
     (a?'仅提交这个组合。将重新调用模型，剪口可能变化。':'沿用原排名、剪口与音画处理，仅本地渲染此版本，模型费用为零。')+
     ' 另存为新任务，保留原成片。</p><div class="line">'+
     (a?'<label><input type="checkbox" id="focusPaid"> 我确认本次模型费用</label>':'')+
     '<button type="button" class="primary" data-single>确认重做 1 条</button><button type="button" data-parent>返回原任务</button></div></section>'
 }
 else if(!chosen){
 html+='<div class="sheet"><h2>选择制作方式</h2><p><span id="scheduleHint"></span></p><p><label>启动方式 <select id="mode">'+(r.modes||["sequential"]).map(m=>'<option value="'+e(m)+'">'+e(modes[m])+'</option>').join("")+'</select></label></p>'+
   '<h3><label><input id="a" type="checkbox"> 增强剧情剪辑　enhanced-1</label></h3><h3><label><input id="b" type="checkbox"> 整剧高光</label></h3>'+
   '<div class="line"><label>目标条数<input id="target" type="number" min="1" max="9007199254740991"></label><label><input id="highlight" type="checkbox"> 独立高光</label><label><input id="prefixed" type="checkbox"> 高光＋完整起始集</label></div>'+
   '<div id="forecast" class="stats"></div><p id="availability" class="warn"></p><p>勾选的分支会向百炼发送对应的代理视频和提示词，可能产生模型费用。所有分支结束后自动清理工作台原片，详细分析保留 30 天。请自行保存原始文件。</p><div class="line"><label class="wide"><input id="paid" type="checkbox"> 确认分支和费用</label><button type="button" class="primary" id="submit" data-confirm>开始制作</button></div></div>'
 }else{
 if(p.focus)html+='<div class="line"><b>单条重做　'+e(focusTitle(p.focus))+'</b><button type="button" data-parent>返回原任务</button></div>';
 html+=dashboard(r);
 if(!r.library?.analysis_expired&&!tracking()&&r.latest.some(a=>a.state==="done"))html+=selectionPanel();
 html+='<div class="line"><button type="button" data-export="0" class="primary" title="成片已自动保存，点击核验最新尝试并生成报告">'+(p.focus?'生成单条报告':'生成全剧报告')+'</button><button type="button" data-refresh>复查交付</button><a href="/api/task/'+key+'/report" target="_blank" rel="noopener">查看报告</a><span class="sub">'+e(modes[chosen.mode])+(p.focus?.side==="b"?'　沿用原剪口　本地渲染':'　原生剪辑　不复用模型结果')+'</span></div>';
 html+='<div class="line filters"><label>分支 <select id="bySide"><option value="">全部</option><option value="a">剧情</option><option value="b">高光</option></select></label><label>尝试 <select id="byAttempt"><option value="">全部</option>'+[...new Set(r.attempts.map(a=>a.attempt))].map(n=>'<option>'+n+'</option>').join("")+'</select></label><label>版本 <select id="byVersion"><option value="">全部</option>'+["enhanced","base","fallback","highlight","prefixed","未知"].map(v=>'<option value="'+v+'">'+label[v]+'</option>').join("")+'</select></label></div>';
 for(const a of [...r.attempts].reverse()){
 const l=a.live,id=a.id,side=a.side,items=l.items||[],latest=r.latest.some(v=>v.id===id);
 html+='<article class="sheet" data-side="'+side+'" data-attempt="'+a.attempt+'"><div class="line"><h2 class="wide">'+(side==="a"?"增强剧情剪辑":"整剧高光")+'　尝试 '+a.attempt+'</h2><b>'+e(p.focus?.side==="b"&&a.state==="sending"?"本地渲染中":branchText(a))+'</b></div><p>'+e(a.batch||"等待接收")+'　'+e(a.binding.slice(0,10))+'　'+e(l.native||"")+' '+e(l.stage||"")+'</p>';
 html+='<p class="sub">本次预估 '+e(money(a.metrics))+'　已知调用 '+(a.metrics.calls??"—")+' 次'+(a.metrics.partial?'　记录待补全':'')+'</p>';
 html+=stageTimes(a);
 if(l.native){
 const planned=side==="b"?l.target*chosen.variants.length:l.expected;
 html+='<div class="stats">'+(side==="a"?metric("已结束",l.closed+" / "+l.total)+metric("无合适片段",l.empty):metric("入选",l.selected+" / "+l.target)+metric("缺口",l.target-l.selected))+metric("目标文件就绪",l.ready+" / "+planned)+metric("异常",l.errors)+'</div>';
 }
 if(a.sent)html+='<p class="sub">等待分发 '+(a.sent-a.started).toFixed(1)+' 秒　'+(a.first?'首片 '+(a.first-a.started).toFixed(1)+' 秒　':'')+(a.finished?'结单 '+(a.finished-a.started).toFixed(1)+' 秒　执行耗时 '+durationText(a.finished-a.sent):'')+(l.archived_only?'　已核验存档 '+l.archived_only+' 份':'')+'</p>';
 if(l.history_pending)html+='<p class="warn">原生用量记录待复查，当前保留上次记录。</p>';
 for(const err of [a.why,l.reason,...(l.issues||[])].filter(Boolean))html+='<p class="warn">'+e(err)+'</p>';
 if(items.length)html+=fileTable(a);
 html+='<div class="line">';
 if((l.ready||l.archived_only)&&a.state!=="isolated")for(const v of new Set(items.filter(x=>x.path).map(x=>x.outcome||x.variant)))html+='<button type="button" data-export="'+id+'" data-variant="'+e(v)+'">生成'+e(label[v])+'报告</button>';
 if(latest&&(a.state==="unknown"||(p.managed&&a.state==="isolated")))html+='<button type="button" data-check="'+id+'">'+(p.combo?'核对原作业':'核对原批次')+'</button>';
 if(!p.managed&&!r.library?.closed&&!p.focus&&latest&&["done","unknown","isolated","rejected"].includes(a.state))html+='<button type="button" data-redo="'+id+'">重新制作此分支</button>';
 if(!p.managed&&!r.library?.closed&&!p.focus&&latest&&l.retryable)html+='<button type="button" data-retry="'+id+'">原批重试</button>';
 html+='</div></article>'
 }
 }
 $("detail").innerHTML=html;drawList();updateTimers();
 if($("forecast")){applyTaskDefaults(n);forecast()}
 if(expanded)$("detail").querySelector("details").open=true;
 $("detail").querySelectorAll(".scroll").forEach((x,i)=>{if(scrolls[i])x.scrollTo(...scrolls[i])});
 if($("bySide")){["bySide","byAttempt","byVersion"].forEach((id,i)=>{$(id).value=filters[i]||"";$(id).onchange=applyFilters});applyFilters()}
}
function metric(k,v){return '<div>'+e(k)+'<strong>'+e(v)+'</strong></div>'}
function settings(){return {mode:$("mode").disabled?"sequential":$("mode").value,a:$("a").checked,b:$("b").checked,target:+$("target").value,variants:["highlight","prefixed"].filter(x=>$(x).checked),paid:$("paid").checked,fingerprint:current.plan.fingerprint}}
function forecast(){
 const both=$("a").checked&&$("b").checked;
 const relay=$("mode").querySelector('option[value="relay"]');
 if(relay){
  relay.disabled=!both||!$("highlight").checked||!$("prefixed").checked;
  if(relay.disabled&&relay.selected){
   $("mode").value=$("mode").querySelector('option[value="staggered"]')?"staggered":"sequential";
   $("mode").dataset.restoreRelay="1";
  }else if(!relay.disabled&&$("mode").dataset.restoreRelay){
   $("mode").value="relay";
   delete $("mode").dataset.restoreRelay;
  }
 }
 $("mode").disabled=!both;
 $("mode").parentElement.hidden=!both;
 $("scheduleHint").textContent=!both?"单个分支独立执行。":$("mode").value==="staggered"
   ?"混剪首片就绪后启动高光。资源紧张时自动等待，两边同时编码可能延长单侧耗时。"
   :$("mode").value==="relay"?"启用双路字幕识别、提前渲染和并行复核。首剧等混剪首片，连续全选接力时下一剧高光可能先于本剧混剪启动。资源不足时等待，识别进程启动失败时使用原流程。"
   :$("mode").value==="sequential"?"混剪结束后启动高光。":"两侧同时启动。";
 const s=settings(),p=current.plan,a=s.a?combo(p.episodes.length):0,b=s.b?s.target*s.variants.length:0;
 const d=current.disk,high=s.b?s.target*s.variants.reduce((sum,v)=>sum+d[v],0):0;
 const required=d.base+d.side*(Number(s.a)+Number(s.b))+a*d.enhanced+high;
 $("forecast").innerHTML=metric("A 组合",a)+metric("B 文件上限",b)+metric("文件上限",a+b)+metric("预留空间",(Math.ceil(required/2**30*10)/10).toFixed(1)+" GiB");
 $("availability").textContent=[s.a&&!online.a?"A 暂不可用，确认后等待恢复":"",s.b&&!online.b?"B 暂不可用，确认后等待恢复":""].filter(Boolean).join("　");
 $("submit").disabled=!!current.library?.quarantined||!s.paid||!(s.a||s.b)||(s.a&&current.issues.length>0)||(s.b&&(!s.variants.length||!Number.isSafeInteger(s.target)||s.target<1))
}
$("detail").oninput=ev=>{
 if(!$("forecast"))return;
 if(ev.target===$("mode"))delete ev.target.dataset.restoreRelay;
 if(ev.target===$("highlight")||ev.target===$("prefixed")){
  $("b").checked=$("highlight").checked||$("prefixed").checked;
 }
 forecast();
};
$("detail").onclick=ev=>{
 const b=ev.target.closest("button");if(!b)return;const d=b.dataset;
 if(d.preview){openPreview(+d.preview,+d.index);return}
 run(async()=>{
  if("cancel" in d){
   const draft=current;
   if(!confirm("取消《"+draft.plan.title+"》的待确认任务？将立即移除任务并清理本次导入缓存，无法撤销。原始文件和其他任务不受影响。"))return;
   const result=await api(draft.id+"/cancel","POST");
   clearDraftInputs(draft.intake);
   if(key===draft.id){
    reset();$("detail").replaceChildren();window.scrollTo(0,0);
    note(result.pending?"任务已取消，部分缓存暂未清理，后台将自动重试。":"任务已取消，已清理本次导入缓存。")
   }
   return
  }
  if("selectClips" in d)await selectClips();
  if(d.compare)await compareClips(b);
  if("parent" in d)show(await api("task/"+current.plan.focus.parent+"?compact=true"));
  if(d.focus){
   const {job,label,variant}=current.attempts.find(a=>a.id===+d.focus).live.items[+d.index];
   note("正在核验原任务与素材…");
   const task=await api(key+"/focus/"+d.focus+"/"+d.index,"POST",{job,label,variant});
   page=1;$("search").value="";show(task);note("已创建单条草稿，请核对范围。尚未提交制作。")
  }
  if("single" in d){
   const p=current.plan,a=p.focus.side==="a",paid=!!$("focusPaid")?.checked;
   if(a&&!paid)throw Error("请先确认本次模型费用");
   show(await api(key+"/confirm","POST",{a,b:!a,paid,focused:true,fingerprint:p.fingerprint,variants:a?[]:[p.focus.variant]}))
  }
  if("reuse" in d){
   if(!$("reuseFirst").value||!$("reuseLast").value)throw Error("请填写完整集号");
   note("正在校验历史素材…");
   const task=await api(key+"/reuse","POST",{title:$("reuseTitle").value,first:+$("reuseFirst").value,last:+$("reuseLast").value});
   page=1;$("search").value="";show(task);note("已复用素材，请核对新清单。尚未提交制作。")
  }
  if("confirm" in d)show(await api(key+"/confirm","POST",settings()));
  if("refresh" in d)show(await api(key+"/refresh","POST"));
  if("seal" in d){try{show(await api(key+"/seal","POST"))}catch(err){show(await api("task/"+key+"?compact=true"));throw err}}
  if(d.fill){
   if(current.plan.source==="files"){
    const input=document.createElement("input");input.type="file";input.accept=".mp4,.mov";input.onchange=()=>run(async()=>{const f=input.files[0];if(f.name!==current.plan.episodes.find(x=>x.episode_index===+d.fill).name)throw Error("文件名与清单不符");await api(key+"/episode/"+d.fill,"PUT",f);show(await api("task/"+key+"?compact=true"))});input.click()
   }else{
    const link=prompt("补填直链，留空使用原地址");if(link===null)return;
    await api(key+"/episode/"+d.fill,"PUT",link);show(await api("task/"+key+"?compact=true"))
   }
  }
  if(d.export){
   note("正在核验 output 中的成片…");
   const r=await api(key+"/export"+(+d.export?"?attempt="+d.export+"&variant="+encodeURIComponent(d.variant):""),"POST");
   note("已核验 "+r.files+" 个，按内容去重后 "+r.unique_files+" 个，未交付 "+r.missing+" 个。报告 "+(r.report_path||r.report))
  }
  if(d.check){const v=await api(key+"/reconcile/"+d.check,"POST");const batch=prompt(current.plan.focus||current.plan.combo?"请输入原单条任务号以核对。":"通过内容与版本核验的候选批次："+v.join("、")+"。输入原批次号以关联。");if(batch){await api(key+"/reconcile/"+d.check+"?batch="+encodeURIComponent(batch),"POST");show(await api("task/"+key+"?compact=true"))}}
  if(d.redo||d.retry){const a=current.attempts.find(x=>x.id===+(d.redo||d.retry));if(confirm("此操作可能重做已完成内容并重复计费。确认只重做 "+a.side.toUpperCase()+" 分支？"))show(await api(key+"/redo/"+a.side+"/"+a.attempt+"?paid=true&native="+!!d.retry,"POST"))}
 })
};
async function health(){
 try{
  const state=await api("services");
  online=state.online;
  $("deviceLabel").textContent=state.device==="cpu"?"CPU":"GPU";
  $("health").innerHTML=["a","b"].map(v=>{
   const ready=online[v], mark=ready?"m7 12 3 3 7-7":"M8 12h8";
   return '<span class="service '+(ready?"ready":"")+'"><svg class="icon" aria-hidden="true" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="'+mark+'"/></svg>'+
    v.toUpperCase()+(ready?" 已就绪":" 不可用")+'</span>'
  }).join("")
 }catch{$("health").textContent="本地服务不可用"}
}
const narrow=matchMedia("(max-width: 60rem)");
$("localSettings").onclick=ev=>{
 if(busy){ev.preventDefault();note("请等待当前操作完成后再打开本地配置。")}
};
function fitQueue(){ $("queue").open=!narrow.matches }
narrow.addEventListener("change",fitQueue);
fitQueue();
order();
initPlayer();health();refresh();setInterval(health,30000);setInterval(updateTimers,1000);
