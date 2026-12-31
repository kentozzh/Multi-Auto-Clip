const {test} = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const path = require("node:path");
const page = {label:{done:"已结束",active:"处理中"}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../static/progress.js"), "utf8"), page);

test("branch labels distinguish failed ranking, shortages and warnings", () => {
  const label = live => page.branchText({side:"b",state:"done",live});
  assert.match(label({native:"failed",reason:"Shortlist exceeded max_tokens=8192",ready:0}), /初筛失败/);
  assert.match(label({native:"partial",selected:4,target:4,ready:8,expected:8}), /交足.*告警/);
  assert.match(label({native:"partial",selected:3,target:4,ready:6,expected:6}), /部分交付/);
  assert.match(label({native:"partial",selected:4,target:4,ready:7,expected:8}), /部分交付/);
  assert.equal(page.branchText({state:"active",live:{native:"failed"}}), "处理中");
});
