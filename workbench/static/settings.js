"use strict";
const defaultsForm=document.getElementById("defaultsForm");
const defaultsState=document.getElementById("defaultsState");
const modeHint=document.getElementById("modeHint");
const fallbackHint=modeHint.textContent;
let current;
const {defaultMix,defaultHighlight,defaultPrefixed,targetRule,fixedTarget,defaultMode}=defaultsForm.elements;
const saved=readTaskDefaults();
defaultMix.checked=saved.mix;
defaultHighlight.checked=saved.highlight;
defaultPrefixed.checked=saved.prefixed;
targetRule.value=saved.rule;
fixedTarget.value=saved.fixed??"";
defaultMode.value=saved.mode;

function updateDefaults(){
  document.getElementById("fixedField").hidden=fixedTarget.disabled=targetRule.value!=="fixed";
  const empty=!defaultMix.checked&&!defaultHighlight.checked&&!defaultPrefixed.checked;
  defaultsForm.querySelector("button").disabled=empty;
  defaultsState.textContent=empty?"请至少勾选一种制作方式。":"";
  updateModeHint();
}
function updateModeHint(){
  const single=defaultMix.checked!==!!(defaultHighlight.checked||defaultPrefixed.checked);
  modeHint.textContent=current==="cpu"?"CPU 兼容版仅支持顺序分发，切回 GPU 版后仍沿用所选偏好。":
    single?"单独制作混剪或高光时，只运行所选分支。":fallbackHint;
}
updateDefaults();
defaultsForm.oninput=updateDefaults;
defaultsForm.onsubmit=event=>{
  event.preventDefault();
  const value={
    mix:defaultMix.checked,highlight:defaultHighlight.checked,prefixed:defaultPrefixed.checked,
    rule:targetRule.value,fixed:fixedTarget.disabled?null:fixedTarget.valueAsNumber,mode:defaultMode.value
  };
  try{
    localStorage.setItem(taskDefaultsKey,JSON.stringify(value));
    defaultsState.textContent="已保存，可返回工作台。";
  }catch{
    defaultsState.textContent="保存失败，请允许浏览器使用本地存储。";
  }
};

const form=document.getElementById("deviceForm"), statusLine=document.getElementById("state");
const apply=form.querySelector("button"), options=form.querySelector("fieldset");
const back=document.getElementById("returnDesk");
const keyForm=document.getElementById("keyForm"),keyState=document.getElementById("keyState");
const keyOptions=keyForm.querySelector("fieldset"),saveKey=keyForm.querySelector("button[type=submit]");
const testKey=document.getElementById("testKey");
const keyInput=document.getElementById("apiKey");
let keyStatus;
const recoveryHint="新任务分发已暂停。请确认密钥和额度，点击“测试连接”验证当前密钥后恢复分发。";
function editKey(message=""){
  const manual=keyForm.elements.source.value==="custom";
  document.getElementById("keyField").hidden=keyInput.disabled=!manual;
  if(!manual)keyInput.value="";
  keyState.textContent=message;
  const savedManual=keyStatus.source==="custom"&&keyStatus.configured;
  const canTestManual=keyInput.value?!!keyInput.value.trim():savedManual;
  testKey.disabled=manual?!canTestManual:!keyStatus.environment;
  saveKey.disabled=manual?!keyInput.value.trim():!keyStatus.environment||keyStatus.source==="environment";
  document.getElementById("keyHint").textContent=manual
    ?savedManual?"留空时测试已保存的密钥。输入新密钥可先测试，保存后才会替换。"
      :"可先测试再保存。密钥由当前 Windows 账户加密保存在本机，不会回显。"
    :!keyStatus.environment?"启动时未检测到 DASHSCOPE_API_KEY。请手动配置，或设置环境变量后重启工作台。"
    :keyStatus.source==="custom"?"切回 DASHSCOPE_API_KEY 后将删除本机保存的手动密钥。"
    :"使用工作台启动时读取的 DASHSCOPE_API_KEY。";
}
function showKey(data){
  keyStatus=data.api_key;
  keyForm.hidden=!keyStatus?.source;
  if(keyForm.hidden)return;
  back.hidden=form.hidden=defaultsForm.hidden=!keyStatus.configured;
  keyOptions.disabled=false;
  keyInput.value="";
  const manual=keyStatus.source==="custom";
  keyForm.elements.source.value=keyStatus.environment?keyStatus.source:"custom";
  document.getElementById("keySummary").textContent=keyStatus.configured
    ?manual?"当前使用手动配置的 API Key。":"当前使用系统环境变量。"
    :manual?"无法读取已保存的密钥，请重新配置后启动引擎。":"尚未配置密钥。保存后将启动工作台和两个引擎。";
  editKey(data.account_blocked?recoveryHint:"");
}
keyForm.oninput=()=>editKey();
testKey.onclick=async()=>{
  if(testKey.disabled)return;
  const source=keyForm.elements.source.value,key=keyInput.value.trim();
  const target=source==="environment"?"环境变量中的密钥":key?"新输入的密钥":"已保存的密钥";
  keyOptions.disabled=saveKey.disabled=testKey.disabled=true;
  keyState.textContent="正在测试"+target+"…";
  let message;
  try{
    const response=await fetch("/api/api-key/test",{
      method:"POST",headers:{"Content-Type":"application/json","X-Workbench":"1"},
      body:JSON.stringify({source,key}),signal:AbortSignal.timeout(13000)
    });
    const data=await response.json();
    message=response.ok&&data.ok===true
      ?"连接成功，"+target+"已通过鉴权。未验证具体模型权限和额度。"
      :data.detail||"测试失败，请稍后重试。";
  }catch(error){
    message=error.name==="TimeoutError"?"连接测试超时，请稍后重试。":"无法完成测试，请检查本地服务。";
  }finally{
    keyOptions.disabled=false;
    editKey(message);
  }
};
keyForm.onsubmit=async event=>{
  event.preventDefault();
  if(saveKey.disabled)return;
  const source=keyForm.elements.source.value;
  const body=JSON.stringify({source,key:keyInput.value.trim()});
  keyInput.value="";
  keyOptions.disabled=saveKey.disabled=testKey.disabled=options.disabled=apply.disabled=true;
  try{
    const response=await fetch("/api/api-key",{method:"POST",headers:{"Content-Type":"application/json","X-Workbench":"1"},body});
    if(!response.ok)throw Error((await response.json()).detail);
    await waitFor(current,source);
  }catch(error){
    keyOptions.disabled=false;
    editKey();
    keyState.textContent=error.message||"保存失败，请刷新页面。";
    options.disabled=!keyStatus.configured;
    apply.disabled=form.elements.device.value===current;
  }
};
async function services(){
  const response=await fetch("/api/services",{cache:"no-store",signal:AbortSignal.timeout(8000)});
  if(!response.ok)throw Error("本地服务不可用，请刷新页面重试。");
  return response.json();
}
function show(data){
  current=data.device;
  showKey(data);
  if(modes[data.mode])defaultMode.options[0].textContent="跟随系统（"+modes[data.mode]+"）";
  updateModeHint();
  for(const radio of form.elements.device){
    radio.checked=radio.value===current;
    radio.closest("label").querySelector("b").hidden=!radio.checked;
  }
  apply.disabled=true;
  options.disabled=!data.switchable;
  statusLine.textContent=data.switchable?"请在任务与传输结束后切换。":"当前实例不支持切换。";
  document.dispatchEvent(new Event("desk-ready"));
}
async function waitFor(target,source){
  options.disabled=apply.disabled=keyOptions.disabled=saveKey.disabled=testKey.disabled=true;
  back.hidden=true;
  const line=source?keyState:statusLine;
  line.textContent="正在重启本地服务，请保留此页面…";
  const until=Date.now()+220000;
  while(Date.now()<until){
    await new Promise(resolve=>setTimeout(resolve,1000));
    try{
      const data=await services();
      if(data.switching)continue;
      if(data.api_key?.configured===false){show(data);return}
      if(!data.online.a||!data.online.b)continue;
      back.hidden=false;
      show(data);
      document.dispatchEvent(new Event("desk-restarted"));
      if(source){
        keyState.textContent=data.api_key?.source===source
          ?data.account_blocked?"已保存。"+recoveryHint:"已保存，两个引擎已就绪。"
          :"密钥来源未切换，请重新检查。";
        return;
      }
      statusLine.textContent=data.device===target?"已切换到 "+target.toUpperCase()+" 版，可返回工作台。":
        "目标版本启动失败，已恢复原版本。请检查设备驱动、运行文件和服务日志。";
      return;
    }catch{}
  }
  back.hidden=false;
  line.textContent="暂时无法确认服务状态。请刷新页面或查看启动日志。";
}
form.onchange=()=>{apply.disabled=form.elements.device.value===current};
form.onsubmit=async event=>{
  event.preventDefault();
  const device=form.elements.device.value;
  if(!device||device===current||apply.disabled)return;
  options.disabled=apply.disabled=true;
  try{
    const response=await fetch("/api/device",{method:"POST",headers:{"Content-Type":"application/json","X-Workbench":"1"},body:JSON.stringify({device})});
    if(!response.ok)throw Error((await response.json()).detail);
    await waitFor(device);
  }catch(error){
    options.disabled=apply.disabled=false;
    statusLine.textContent=error.message||"切换失败，请刷新页面。";
  }
};
services().then(data=>data.switching?waitFor(data.switching):show(data))
  .catch(()=>{statusLine.textContent="本地服务不可用，请刷新页面。"});
