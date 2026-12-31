"use strict";

function money(m) {
  if (m?.cny == null) return "待核实";
  return "¥" + m.cny + (m.partial ? " *" : "");
}

function clockText(seconds) {
  const n = Math.max(0, Math.round(seconds));
  return (n >= 60 ? Math.floor(n / 60) + " 分 " : "") + n % 60 + " 秒";
}

function durationText(seconds) {
  const n = Math.max(0, Math.floor(seconds));
  return [Math.floor(n / 3600), Math.floor(n / 60) % 60, n % 60]
    .map(value => String(value).padStart(2, "0")).join(":");
}

function elapsed(timing, status) {
  if (timing.finished != null) return durationText(timing.elapsed_seconds);
  if (status !== "进行中") return "待核实";
  return '<span data-running-since="' + Number(timing.started) + '"></span>';
}

function updateTimers() {
  const now = Date.now() / 1000;
  for (const timer of document.querySelectorAll("[data-running-since]")) {
    timer.textContent = durationText(now - Number(timer.dataset.runningSince));
  }
}

function batchTimes(r) {
  const t = r.timing;
  if (!t) return "";
  const stamp = value => new Date(value * 1000).toLocaleString("zh-CN", {hour12:false});
  return '<div class="line batch-times"><b>批次执行耗时　' + elapsed(t, r.status) + '</b>' +
    (t.queue_seconds == null ? "" : '<span>排队 ' + durationText(t.queue_seconds) + '</span>') +
    '<span>开始 ' + stamp(t.started) + '</span>' +
    (t.finished == null ? "" : '<span>结束 ' + stamp(t.finished) + '</span>') + '</div>';
}

function branchText(a) {
  const l = a.live || {};
  if (a.state !== "done") return label[a.state] || a.state;
  if (l.native === "failed") {
    return a.side === "b" && /Shortlist exceeded max_tokens/.test(l.reason || "") ?
      "高光初筛失败（输出超限）" : "制作失败";
  }
  if (l.native === "partial" || l.partial) {
    const full = l.ready > 0 && l.ready === l.expected &&
      (a.side === "a" || l.selected === l.target);
    return full ? "已交足，有告警" : l.ready ? "部分交付" : "未交付";
  }
  return l.ready ? "已交足" : label.done;
}

function dashboard(r) {
  const etaTime = seconds => new Date(Date.now() + seconds * 1000).toLocaleString("zh-CN",
    {month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false});
  const queue = r.queue;
  const latest = r.attempts.filter(a => r.latest.some(v => v.id === a.id));
  const ready = latest.reduce((n, a) => n + (a.live.ready || 0), 0);
  const lines = latest.map(a => {
    const l = a.live, isA = a.side === "a";
    const total = isA ? r.choice.total : r.choice.target * r.choice.variants.length;
    const n = isA ? l.closed || 0 : l.ready || 0;
    const running = l.items?.find(x => x.status === "running");
    const local = r.plan.focus?.side === "b";
    const stage = a.state === "active" ? l.stage || running?.stage || "" : "";
    const eta = a.metrics.remaining;
    return '<div class="branch"><div class="line"><b>' + (isA ? "A　剧情剪辑" : "B　整剧高光") +
      '</b><span class="wide sub">' + e(local && a.state === "sending" ? "本地渲染中" : branchText(a)) + '　' + e(stage) +
      '</span><strong>' + e(money(a.metrics)) + '</strong></div>' +
      '<progress aria-label="' + (isA ? "组合已结束" : "目标文件已就绪") + '" value="' + n + '" max="' + total + '"></progress>' +
      '<div class="line sub"><span class="wide">' + (isA ? "已结束组合 " : "目标文件就绪 ") +
      n + ' / ' + total + '</span><span>' + (eta != null ? "按当前速度还需约 " + clockText(eta) :
        a.state === "active" ? "剩余时间待估" : e(a.why || "")) + '</span></div></div>';
  });
  return '<section class="sheet dashboard"><div class="line"><h2 class="wide">制作进度</h2>' +
    '<span>就绪 ' + ready + ' 份</span><span>模型调用 ' + (r.summary.calls ?? "—") + ' 次</span>' +
    '<strong>预估 ' + e(money(r.summary)) + '</strong></div>' + batchTimes(r) + lines.join("") +
    (queue ? '<p>前方 ' + queue.ahead + ' 批，预计 ' + etaTime(queue.start_in) +
      ' 开始，' + etaTime(queue.finish_in) + ' 完成。按近期单独混剪和在途进度估算，未计入额外资源等待。</p>' : '') +
    (r.plan.focus?.side === "b" ? '<p>只渲染所选版本，无新增模型调用。</p>' :
    '<p>仅统计各分支最新尝试，历史尝试费用见下方。高光按批次计费，以供应商账单为准。</p>') +
    (r.summary.partial ? '<p class="pending">* 用量尚未齐全，仅汇总已知记录。结单后可复查交付。</p>' : '') +
    '</section>';
}

function stageTimes(a) {
  const names = {prepare:"素材准备", perception:"分集感知", planning:"剧情规划",
    validation:"校验", scene_analysis:"场景分析", enhancement:"增强分析", cut_review:"剪口复核",
    render:"渲染", technical:"成片技检", delivery:"交付",
    analysis:"分窗分析", selection:"选择与复核", publish:"发布"};
  const stages = Object.entries(a.metrics.stages || {}).sort((a,b) => b[1].ms - a[1].ms);
  if (!stages.length) return "";
  const rows = stages.map(([key, v]) => {
    const hits = v.measured ? v.hits + " / " + v.measured + "（" +
      (100 * v.hits / v.measured).toFixed(1) + "%）" : "—";
    return "<tr><td>" + e(names[key] || key) + "</td><td>" +
      (v.ms / 1000).toFixed(3) + "</td><td>" + hits + "</td></tr>";
  });
  const prepared = a.live?.timings?.prefix_prepare;
  const counts = prepared && [prepared.started, prepared.used, prepared.skipped, prepared.failed];
  const prefix = counts && counts.every(n => Number.isSafeInteger(n) && n >= 0)
    ? " 高光接原片提前制作 " + counts[0] + " 条，采用 " + counts[1] +
      " 条，资源不足跳过 " + counts[2] + " 条，异常回退 " + counts[3] + " 条。"
    : "";
  return '<details><summary>阶段耗时与缓存</summary><p class="sub">' +
    (a.side === "a" ? "按已记录的组合累计，阶段可能并行。画面及对白逐事件核验另计。" :
      "按整批计时，分析缓存统计复用的窗口。" + prefix) +
    '</p><div class="scroll"><table><tr><th>阶段</th><th>耗时（秒）</th><th>缓存命中 / 已记录</th></tr>' +
    rows.join("") + '</table></div></details>';
}

function fileTable(a) {
  const rows = a.live.items.map((v, i) => {
    const kind = v.outcome || v.variant;
    const status = ({event_insufficient:"关键事件证据不足",event_mismatch:"关键事件不匹配"})[v.reason] ||
      v.reason || v.review || (v.status === "succeeded" ? "" : v.stage);
    const available = v.path && !["isolated","unknown"].includes(a.state);
    let actions = available ?
      '<button type="button" data-preview="' + a.id + '" data-index="' + i + '">预览</button>' : '—';
    if (a.state === "done" && current.library && !current.library.closed && !current.library.quarantined && !current.plan.focus) {
      actions += ' <button type="button" data-focus="' + a.id + '" data-index="' + i + '">单条重做</button>';
    }
    return '<tr data-version="' + e(kind) + '"><td>' + e(v.label) +
      (v.used_count ? "　入剪 " + v.used_count + " 集" : "") + '</td><td>' +
      e(label[kind] || kind) + ' ' + e(v.title) + '</td><td>' +
      e(label[v.status] || v.status) + ' ' + e(status) + '</td><td>' +
      (a.side === "a" ? e(money(a.metrics.jobs[v.job])) : current.plan.focus ? "¥0" : "批次共用") +
      '</td><td>' + actions + '</td></tr>';
  });
  return '<div class="scroll"><table class="deliveries"><tr><th>范围 / 名次</th><th>版本</th><th>进度</th>' +
    '<th>预估费用</th><th>文件</th></tr>' + rows.join("") + '</table></div>';
}

let playing = null;
function drawMarks() {
  const {aid, item} = playing;
  const marks = current.marks.filter(m => m.id === aid && m.job === item.job &&
    m.variant === item.variant && m.label === item.label);
  $("marks").innerHTML = marks.sort((a,b) => a.ms-b.ms).map(m =>
    '<button type="button" data-ms="' + m.ms + '">' + (m.ms/1000).toFixed(2) +
    ' 秒　' + e(m.text) + '</button>').join("");
}

function openPreview(aid, index) {
  const a = current.attempts.find(x => x.id === aid);
  const item = a.live.items[index];
  const url = key + "/file/" + aid + "/" + index;
  playing = {aid, item, url};
  $("clipTitle").textContent = (label[item.outcome || item.variant] || "成片") + "　" + item.label;
  $("playState").textContent = "正在核验成片";
  $("comment").value = "";
  $("addMark").disabled = true;
  drawMarks();
  $("player").showModal();
  $("video").src = "/api/" + url + "?preview=true";
  $("video").playbackRate = +$("rate").value;
  $("video").play().catch(() => {});
}

function initPlayer() {
  const video = $("video"), player = $("player");
  $("closePlayer").onclick = () => player.close();
  player.onclose = () => {
    playing = null;
    video.pause();
    video.removeAttribute("src");
    video.load();
  };
  video.onloadedmetadata = () => {
    $("playState").textContent = "标记保存在本机任务记录中";
    $("addMark").disabled = false;
    video.playbackRate = +$("rate").value;
  };
  video.onerror = () => {
    $("playState").textContent = "无法预览，请复查交付并检查 output 目录";
    $("addMark").disabled = true;
  };
  $("rate").onchange = () => video.playbackRate = +$("rate").value;
  $("marks").onclick = ev => {
    if (ev.target.dataset.ms) video.currentTime = +ev.target.dataset.ms / 1000;
  };
  $("comment").onfocus = () => video.pause();
  $("annotate").onsubmit = async ev => {
    ev.preventDefault();
    if (!playing || $("addMark").disabled) return;
    const clip = playing, {job, label, variant} = clip.item;
    $("addMark").disabled = true;
    try {
      const mark = await api(clip.url + "/mark", "POST", {
        job, label, variant, ms:Math.round(video.currentTime*1000), text:$("comment").value
      });
      if (playing !== clip) return;
      current.marks.push(mark);
      if ($("ranking")) $("ranking").textContent = "标记已更新，请重新选片。";
      drawMarks();
      $("comment").value = "";
      $("playState").textContent = "已保存，点击标记可定位";
    } catch (err) {
      if (playing === clip) $("playState").textContent = err.message;
    } finally {
      if (playing === clip) $("addMark").disabled = false;
    }
  };
}

function focusTitle(f) {
  return f.side === "a" ? "剧情第 " + f.label + " 集" :
    "高光第 " + f.label + " 名　" + label[f.variant];
}

function selectionPanel() {
  return '<section class="sheet"><div class="line"><h2 class="wide">选片推荐</h2>' +
    '<label>推荐前 <input id="pickLimit" type="number" min="1" max="100" value="10"> 条</label>' +
    '<button type="button" data-select-clips>分析成片</button></div>' +
    '<p class="sub">仅分析各分支最新已完成的成片。剧情按技检和叙事证据评分，高光沿用引擎评分。' +
    '同一高光的不同版本、原片时间重叠 ≥ 80% 的片段合并推荐。人工标记项留待复核，全部文件保留。</p>' +
    '<div id="ranking" aria-live="polite"></div></section>';
}

async function selectClips() {
  const limit = +$("pickLimit").value, panel = $("ranking");
  if (!Number.isInteger(limit) || limit < 1 || limit > 100) throw Error("推荐数量须为 1 至 100");
  panel.textContent = "正在读取剪辑记录…";
  const {items, picks, unique} = await api("task/" + key + "/selection?limit=" + limit);
  if (panel !== $("ranking")) return;
  const byRef = new Map(items.map(x => [x.ref, x]));
  function preview(x) {
    const [id, i] = x.ref.split("/");
    const text = (x.side === "a" ? "剧情 " : "高光 #") + x.label + "　" + (label[x.version] || x.version);
    return '<button type="button" data-preview="' + id + '" data-index="' + i + '">' + e(text) + '</button>';
  }
  function table(rows) {
    if (!rows.length) return "";
    return '<div class="scroll"><table><tr><th>点击预览</th><th>评分</th><th>依据与对照</th></tr>' +
      rows.map(x => {
        const peer = byRef.get(x.similar);
        const related = peer ? '<div>' + e(x.reason) + ' ' + x.overlap + '%　' + preview(peer) +
          (x.reason === "时间线相近" ? ' <button type="button" data-compare="' + x.ref +
          '" data-peer="' + peer.ref + '">抽帧比对</button>' : '') + '</div>' : '';
        return '<tr><td>' + preview(x) + '</td><td><b>' + (x.score ?? "—") +
          '</b></td><td>' + related + e(x.notes.join("　")) + '</td></tr>';
      }).join("") + '</table></div>';
  }
  const rest = items.filter(x => !picks.includes(x.ref));
  panel.innerHTML = '<b>推荐 ' + picks.length + ' 条</b>　共 ' + items.length + ' 份　去重后可选 ' +
    unique + ' 条' + table(picks.map(ref => byRef.get(ref))) +
    (rest.length ? '<details><summary>其他成片与相似项（' + rest.length + '）</summary>' + table(rest) + '</details>' : '');
}

async function compareClips(button) {
  const {compare:left,peer:right} = button.dataset;
  button.textContent = "比对中…";
  try {
    const {usable, matched} = await api(key + "/compare", "POST", {left, right});
    button.textContent = usable ? matched + " / " + usable + " 个有效采样画面相近" : "有效帧不足，请预览";
  } catch (err) {
    button.textContent = "重新比对";
    throw err;
  }
}
