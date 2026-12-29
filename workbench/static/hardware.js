"use strict";

(() => {
  const el=id=>document.getElementById(id);
  const detect=el("detect"), use=el("useSuggestion"), hint=el("fillHint");
  const states={ready:"满足条件",wait:"暂时受限",unsupported:"条件不足",unknown:"无法确认"};
  const versions={cpu:"CPU 兼容版",gpu:"GPU 高性能版"};
  const size=value=>Number.isFinite(value)?(value/1024).toFixed(1)+" GiB":"未知";
  const memory=(free,total)=>size(free)+" 可用 / "+size(total);
  const percent=value=>Number.isFinite(value)?value+"%":"未知";
  let report, advice;

  function facts(m){
    el("hwCpu").textContent=m.cpu_name||"未能读取处理器型号";
    el("cpuLoad").textContent=[m.cores&&m.cores+" 核",m.threads&&m.threads+" 线程",
      "使用率 "+percent(m.cpu)].filter(Boolean).join(" · ");
    el("hwGpu").textContent=m.gpu_name||m.display||"未能读取显卡型号";
    el("gpuLoad").textContent=m.gpu_name?"GPU "+percent(m.gpu)+" · 编码 "+percent(m.nvenc)+" · 解码 "+percent(m.nvdec):"未获取 NVIDIA 设备负载";
    el("hwRam").textContent=memory(m.ram,m.ram_total);
    el("hwVram").textContent=m.gpu_name?memory(m.vram,m.vram_total):"未获取";
    el("hwSystem").textContent=[m.os+" "+(m.windows_x64?"x64":m.arch),
      m.driver&&"驱动 "+m.driver,"工作盘 "+(m.drive||"")+"  "+memory(m.disk,m.disk_total)].filter(Boolean).join("　");
  }

  function recommend(){
    if(!report)return;
    hint.hidden=true;
    const mix=defaultsForm.hidden||defaultMix.checked, high=defaultsForm.hidden||defaultHighlight.checked,
      prefix=defaultsForm.hidden||defaultPrefixed.checked;
    el("hwScope").textContent=defaultsForm.hidden?"按三项全选和当前空闲资源估算。":"按下方勾选项和当前空闲资源估算。";
    const profile=mix?(high&&prefix?"all":high||prefix?"dual":"mix"):prefix?"prefixed":high?"highlight":null;
    advice=report.profiles[profile];
    el("hwAdvice").querySelector(".hwChecks").hidden=!advice;
    use.hidden=true;
    if(!advice){
      el("suggestion").textContent="请至少勾选一种制作方式";
      el("suggestionWhy").textContent="选择后会重新计算建议。";
      return;
    }
    for(const key of ["cpu","gpu"]){
      const check=el(key+"Check");
      check.dataset.state=advice[key].state;
      check.textContent=states[advice[key].state];
      el(key+"Why").textContent=advice[key].detail;
    }
    const {device,mode,reason}=advice;
    el("suggestion").textContent=device?"推荐 "+versions[device]+" · "+modes[mode]:"暂不建议启动制作";
    el("suggestionWhy").textContent=reason;
    if(!device||defaultsForm.hidden||form.hidden||!current)return;
    const changeDevice=form.elements.device.value!==device;
    use.hidden=(changeDevice&&options.disabled)||(!changeDevice&&defaultMode.value===mode);
  }

  use.onclick=()=>{
    if(!advice?.device||defaultsForm.hidden||detect.disabled)return;
    const {device,mode}=advice;
    if(form.elements.device.value!==device){
      if(options.disabled)return;
      form.elements.device.value=device;
      form.dispatchEvent(new Event("change"));
    }
    defaultMode.value=mode;
    defaultMode.dispatchEvent(new Event("input",{bubbles:true}));
    use.hidden=true;
    hint.hidden=false;
    hint.textContent="建议已填入，尚未保存。请点击「保存任务默认值」"+
      (device!==current?"，再到页底点击「保存并切换」。":"。");
  };

  async function refresh(){
    if(detect.dataset.loading)return;
    detect.dataset.loading="1";
    detect.disabled=use.disabled=true;
    el("sampleTime").textContent="正在检测…";
    try{
      const response=await fetch("/api/hardware",{cache:"no-store",signal:AbortSignal.timeout(10000)});
      if(!response.ok)throw Error();
      report=await response.json();
      facts(report.machine);
      recommend();
      el("hwResult").hidden=false;
      el("sampleTime").textContent=new Date().toLocaleTimeString("zh-CN",{hour12:false})+" 更新";
    }catch{
      report=advice=null;
      el("hwResult").hidden=true;
      el("sampleTime").textContent="检测失败，请重试";
    }finally{
      delete detect.dataset.loading;
      detect.disabled=use.disabled=false;
    }
  }
  detect.onclick=refresh;
  defaultsForm.addEventListener("change",recommend);
  defaultsForm.addEventListener("submit",()=>{hint.hidden=true});
  form.addEventListener("change",recommend);
  document.addEventListener("desk-ready",recommend);
  document.addEventListener("desk-restarted",refresh);
  refresh();
})();
