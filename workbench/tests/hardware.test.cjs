// Offline browser exercise of settings. No profile, live service or cloud key needed.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const path=require("node:path");
const {chromium}=require("playwright");

test("hardware suggestions track the selection without switching or saving",async t=>{
  const browser=await chromium.launch({channel:"msedge",headless:true});
  t.after(()=>browser.close());
  const page=await browser.newPage();
  page.setDefaultTimeout(5000);
  const errors=[], writes=[];
  page.on("pageerror",e=>errors.push(e.message));
  const ready={state:"ready",detail:"满足测试条件"};
  const gpu={cpu:ready,gpu:ready,device:"gpu",reason:"测试"};
  const machine={cpu_name:"Example CPU",gpu_name:"Example GPU",cores:8,threads:16,os:"Windows 11",
    windows_x64:true,drive:"D:",ram_total:32000,ram:18000,vram_total:8192,vram:6144,disk:100000};
  const profiles={all:{...gpu,mode:"relay"},dual:{...gpu,mode:"staggered"},
    mix:{...gpu,mode:"sequential"},prefixed:{...gpu,mode:"sequential"},
    highlight:{...gpu,mode:"sequential"}};
  let probes=0;
  await page.route("**/*",route=>{
    const req=route.request(), url=new URL(req.url());
    if(req.method()!=="GET")writes.push(url.pathname);
    if(url.pathname==="/api/services")return route.fulfill({json:{device:"cpu",switchable:true,mode:"sequential"}});
    if(url.pathname==="/api/hardware"){
      probes++;
      if(probes===2)return route.fulfill({status:503});
      return route.fulfill({json:{machine,profiles}});
    }
    if(url.pathname.startsWith("/api/"))return route.abort();
    const file=url.pathname==="/settings"?"settings.html":path.basename(url.pathname);
    return route.fulfill({path:path.join(__dirname,"../static",file)});
  });
  await page.goto("http://127.0.0.1:8100/settings");
  await page.waitForSelector("#hwResult");
  assert.match(await page.textContent("#suggestion"),/GPU 高性能版.*多剧错峰接力/);
  assert.equal(await page.isChecked('[value="cpu"]'),true);
  await page.uncheck("#defaultHighlight");
  assert.match(await page.textContent("#suggestion"),/首片错峰并行/);
  await page.uncheck("#defaultMix");
  assert.match(await page.textContent("#suggestion"),/顺序分发/);
  assert.equal(probes,1);
  await page.check("#defaultMix");
  await page.click("#useSuggestion");
  assert.ok(await page.isChecked('[value="gpu"]'));
  assert.equal(await page.inputValue("#defaultMode"),"staggered");
  assert.equal(await page.evaluate(()=>localStorage.length),0);
  await page.click("#detect");
  await page.waitForSelector("#hwResult",{state:"hidden"});
  await page.click("#detect");
  await page.waitForSelector("#hwResult");
  assert.equal(probes,3);
  await page.setViewportSize({width:360,height:780});
  assert.ok(await page.locator("#hardware").evaluate(el=>el.scrollWidth<=el.clientWidth));
  assert.deepEqual(writes,[]);
  assert.deepEqual(errors,[]);
});
