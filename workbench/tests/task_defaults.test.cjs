// Run with node --test workbench/tests/task_defaults.test.cjs and Playwright installed.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const {chromium} = require("playwright");

test("task defaults persist, respect scheduling constraints and allow per-task edits", async t => {
  const browser = await chromium.launch({channel:"msedge", headless:true});
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(4000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  let count = 5, modes = ["relay","staggered","sequential"];
  const root = "http://127.0.0.1:8100";
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== root) return route.abort();
    const name = url.pathname;
    if (name === "/api/services") return route.fulfill({json:{device:"gpu",mode:"relay",online:{a:true,b:true}}});
    if (name === "/api/tasks") return route.fulfill({json:{items:[],total:0}});
    if (name.startsWith("/api/")) return route.abort();
    const file = name === "/" ? "index.html" : name === "/settings" ? "settings.html" : path.basename(name);
    return route.fulfill({path:path.join(__dirname,"../static",file)});
  });
  async function preview() {
    await page.goto(root);
    return page.evaluate(({count,modes}) => {
      const episodes = Array.from({length:count}, (_,i) => ({episode_index:i+1}));
      show({id:"draft",sealed:true,plan:{first:1,episodes,fingerprint:"test"},modes,issues:[],
            received:[],latest:[],disk:{base:0,side:0,enhanced:1,highlight:1,prefixed:1}});
      return settings();
    }, {count,modes});
  }
  const save = () => page.click("#defaultsForm button[type=submit]");
  assert.deepEqual(await preview(), {a:true,b:true,target:5,variants:["highlight","prefixed"],
                                    mode:"relay",paid:false,fingerprint:"test"});
  await page.click("#localSettings");
  await page.uncheck("#defaultMix");
  await page.uncheck("#defaultHighlight");
  await page.uncheck("#defaultPrefixed");
  assert.equal(await page.isDisabled("#defaultsForm button"),true);
  await page.check("#defaultMix");
  await page.check("#defaultHighlight");
  await page.selectOption("#targetRule","half");
  await save();
  await page.reload();
  assert.equal(await page.isChecked("#defaultPrefixed"),false);
  assert.equal(await page.inputValue("#targetRule"),"half");
  assert.deepEqual(await preview(), {a:true,b:true,target:3,variants:["highlight"],
                                    mode:"staggered",paid:false,fingerprint:"test"});
  await page.check("#prefixed");
  assert.equal(await page.inputValue("#mode"),"relay");
  await page.fill("#target","8");
  await page.check("#paid");
  assert.equal(await page.isEnabled("#submit"),true);
  count = 4;
  assert.equal((await preview()).target,2);
  assert.equal(await page.isChecked("#paid"),false);
  count = 2;
  modes = ["sequential","staggered","relay"];
  assert.equal((await preview()).mode,"sequential");
  await page.goto(root+"/settings");
  await page.check("#defaultPrefixed");
  await page.selectOption("#defaultMode","relay");
  await save();
  assert.equal((await preview()).mode,"relay");
  await page.goto(root+"/settings");
  count = 5;
  modes = ["relay","staggered","sequential"];
  await page.selectOption("#targetRule","fixed");
  await page.fill("#fixedTarget","1.5");
  await save();
  assert.equal(await page.locator("#fixedTarget").evaluate(input => input.validity.valid),false);
  await page.fill("#fixedTarget","7");
  await page.selectOption("#defaultMode","sequential");
  await save();
  assert.deepEqual(await preview(), {a:true,b:true,target:7,variants:["highlight","prefixed"],
                                    mode:"sequential",paid:false,fingerprint:"test"});
  await page.goto(root+"/settings");
  await page.selectOption("#defaultMode","staggered");
  await save();
  assert.equal((await preview()).mode,"staggered");
  modes = ["sequential"];
  assert.equal((await preview()).mode,"sequential");
  await page.goto(root+"/settings");
  await page.uncheck("#defaultMix");
  await page.uncheck("#defaultHighlight");
  await save();
  assert.deepEqual(await preview(), {a:false,b:true,target:7,variants:["prefixed"],
                                    mode:"sequential",paid:false,fingerprint:"test"});
  await page.goto(root+"/settings");
  await page.check("#defaultMix");
  await page.uncheck("#defaultPrefixed");
  await save();
  assert.equal((await preview()).b,false);
  await page.check("#highlight");
  assert.equal(await page.isChecked("#b"),true);
  await page.evaluate(() => localStorage.setItem(taskDefaultsKey,"invalid"));
  assert.equal((await preview()).target,5);
  assert.deepEqual(errors,[]);
});
