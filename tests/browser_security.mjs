import fs from "node:fs/promises";
import path from "node:path";
import { createRequire } from "node:module";

const modules = process.env.NODE_RUNTIME_MODULES;
const require = createRequire(modules ? path.join(modules, "package.json") : import.meta.url);
const { chromium } = require("playwright");
const browser = await chromium.launch({ channel: process.env.BROWSER_CHANNEL || "msedge", headless: true });
const evidence = process.env.AUDIT_EVIDENCE_RUN_DIR;
const email = "audit'onpointerover='alert`1`'@example.com";
try {
  const page = await browser.newPage({ viewport: { width: 1100, height: 700 } });
  await page.route("**/*", (route) => route.abort());
  let dialogs = 0;
  page.on("dialog", async (dialog) => { dialogs++; await dialog.dismiss(); });
  await page.setContent("<table><tbody id='modalJoinedMembersTableBody'></tbody></table><table><tbody id='modalInvitedMembersTableBody'></tbody></table>");
  await page.addScriptTag({ path: path.resolve("app/static/js/main.js") });
  const result = await page.evaluate(async (email) => {
    window.apiCall = async () => ({ success: true, data: { members: [
      { email, user_id: "synthetic-user", role: "member", status: "joined", seat_type: "standard" },
      { email, user_id: "synthetic-user", role: "member", status: "invited", seat_type: "standard" },
    ] } });
    await window.loadModalMemberList(1);
    return {
      injectedHandlers: document.querySelectorAll("[onpointerover]").length,
      buttons: document.querySelectorAll("button").length,
      literalEmailPresent: document.body.textContent.includes(email),
    };
  }, email);
  await page.locator("button").evaluateAll((buttons) => {
    for (const button of buttons) button.dispatchEvent(new Event("pointerover"));
  });
  const actions = await page.evaluate(() => {
    const calls = [];
    window.switchMemberSeatType = (...args) => calls.push(["switch", ...args.slice(0, 4)]);
    window.deleteMember = (...args) => calls.push(["delete", ...args.slice(0, 3)]);
    window.revokeInvite = (...args) => calls.push(["revoke", ...args.slice(0, 2)]);
    for (const button of document.querySelectorAll("button")) button.click();
    return calls;
  });
  Object.assign(result, { dialogs, actions });
  if (evidence) {
    await fs.writeFile(path.join(evidence, "dom-xss-result.json"), JSON.stringify(result, null, 2));
    await page.screenshot({ path: path.join(evidence, "dom-xss-table.png") });
  }
  console.log(JSON.stringify(result));
  const actionEmails = actions.map((action) => action[action[0] === "revoke" ? 2 : 3]);
  if (result.injectedHandlers || dialogs || actions.length !== 3 || !result.literalEmailPresent ||
      actionEmails.some((value) => value !== email)) process.exitCode = 1;
} finally {
  await browser.close();
}
