"use strict";

const taskDefaultsKey="maac.taskDefaults.v1";
const modes={sequential:"顺序分发",staggered:"首片错峰并行",relay:"多剧错峰接力",together:"同启"};

function readTaskDefaults(){
  const initial={mix:true,highlight:true,prefixed:true,rule:"episodes",fixed:null,mode:"auto"};
  try{
    const value=JSON.parse(localStorage.getItem(taskDefaultsKey));
    if(value && ["mix","highlight","prefixed"].every(k=>typeof value[k]==="boolean") &&
       (value.mix||value.highlight||value.prefixed) &&
       ["episodes","half","fixed"].includes(value.rule) &&
       (value.fixed===null && value.rule!=="fixed" || Number.isSafeInteger(value.fixed) && value.fixed>0) &&
       ["auto","relay","staggered","sequential"].includes(value.mode))return value;
  }catch{
    // Browser storage may be blocked or contain invalid JSON.
  }
  return initial;
}

function applyTaskDefaults(count){
  const value=readTaskDefaults();
  document.getElementById("a").checked=value.mix;
  document.getElementById("b").checked=value.highlight||value.prefixed;
  document.getElementById("highlight").checked=value.highlight;
  document.getElementById("prefixed").checked=value.prefixed;
  document.getElementById("target").value=value.rule==="fixed"?value.fixed:
    value.rule==="half"?Math.ceil(count/2):count;
  const mode=document.getElementById("mode");
  // The server orders the allowed modes for this device and episode count.
  if(Array.from(mode.options).some(option=>option.value===value.mode))mode.value=value.mode;
}
