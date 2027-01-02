import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { checkOwnerExperiments } from "./owner_experiments_browser.mjs";

const require = createRequire(new URL("./browser/package.json", import.meta.url));
const { chromium } = require("playwright");

const baseURL = process.env.ZONT_ARCHIVE_E2E_URL ?? "http://127.0.0.1:18086";
const credentials = { username: "stage18", password: "stage18-secret" };

const browser = await chromium.launch({ headless: true });
const context = await browser.newContext({ httpCredentials: credentials, viewport: { width: 1280, height: 900 } });
const page = await context.newPage();

try {
  await checkOwnerExperiments(page, baseURL);
  const anonymous = await browser.newContext();
  for (const path of ["/", "/latest.html", "/reports.json", "/daily/2026-08-05.html", "/api/health", "/za/"] ) {
    const unauthenticated = await anonymous.request.get(`${baseURL}${path}`);
    assert.equal(unauthenticated.status(), 401, `${path} must remain behind Basic Auth`);
  }
  await anonymous.close();

  for (const path of ["/.publication-cache.sqlite3", "/za/.publication-cache.sqlite3"]) {
    const response = await context.request.get(`${baseURL}${path}`);
    assert.equal(response.status(), 403, `${path} is private process state`);
  }

  for (const path of ["/", "/latest.html", "/daily/2026-08-05.html", "/za/latest.html", "/za/daily/2026-08-05.html"]) {
    const response = await context.request.get(`${baseURL}${path}`);
    assert.equal(response.status(), 200, `${path} is a protected direct report URL`);
    assert.match(await response.text(), /archive-nojs[\s\S]*latest\.html/, `${path} retains a no-JS latest fallback`);
  }

  const eagerApiReads = [];
  page.on("request", request => {
    if (/\/api\/(equipment|gas-tariffs|reports\/|ai|recommendations\/)/.test(new URL(request.url()).pathname)) {
      eagerApiReads.push(request.url());
    }
  });
  await page.goto(`${baseURL}/`, { waitUntil: "networkidle" });
  assert.deepEqual(eagerApiReads, [], "owner, feedback, AI, and job status reads wait for their forms");
  assert.match(page.url(), /\/$/, "root keeps its stable landing URL");
  await page.locator("[data-archive-navigation]").waitFor();
  assert.equal(await page.locator('[data-archive-action="latest"][href]').count(), 0);

  const background = () => page.evaluate(() => getComputedStyle(document.body).backgroundColor);
  const light = await background();
  await page.emulateMedia({ colorScheme: "dark" });
  assert.notEqual(await background(), light);
  assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme), "dark");
  await page.emulateMedia({ media: "print" });
  assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme), "light");
  await page.emulateMedia({ media: "screen", colorScheme: "light" });
  assert.equal(await background(), light);

  assert.equal(await page.locator(".archive-picker").getAttribute("open"), null);
  assert.equal(await page.locator("#system-profile").getAttribute("open"), null);
  assert.equal(await page.locator(".feedback-note").first().isVisible(), false);
  assert.equal(await page.locator("#debug-toggle").isChecked(), false);
  await page.locator("#debug-toggle").check();
  assert.equal(await page.locator("body").evaluate(e => e.classList.contains("debug-mode")), true);
  await page.reload({waitUntil: "networkidle"});
  assert.equal(await page.locator("#debug-toggle").isChecked(), true);
  await page.locator("#debug-toggle").uncheck();
  const controls = page.locator(".archive-controls");
  await assert.equal(await controls.isVisible(), true, "controls appear after the manifest loads");
  assert.equal(await page.locator(".archive-day.available").count(), 3, "only completed sparse daily reports are selectable");
  assert.equal(await page.locator(".archive-day.available.selected").count(), 1);

  await page.locator('[data-archive-action="previous"]').click();
  await page.waitForURL("**/daily/2026-08-03.html");
  await page.locator('[data-archive-action="previous"]').click();
  await page.waitForURL("**/daily/2026-08-01.html");
  await page.locator('[data-archive-action="next"]').click();
  await page.waitForURL("**/daily/2026-08-03.html");
  await page.locator('[data-archive-action="latest"]').click();
  await page.waitForURL("**/daily/2026-08-05.html");

  await page.locator(".archive-picker > summary").click();
  const beforeMonthArrow = page.url();
  await page.locator('[data-archive-month="previous"]').click();
  assert.equal(page.url(), beforeMonthArrow, "month arrows change the calendar only");
  await page.locator('[data-archive-month="next"]').click();
  assert.equal(page.url(), beforeMonthArrow, "month arrows never navigate the report");

  // Changing report kind opens its newest publication with the picker closed.
  for (const prefix of ["/", "/za/"]) {
    await page.setViewportSize({width: prefix === "/" ? 1280 : 390, height: 900});
    await page.goto(`${baseURL}${prefix}daily/2026-08-01.html`, {waitUntil: "networkidle"});
    for (const [kind, date] of [["weekly", "2026-07-27"], ["monthly", "2026-07-01"],
      ["seasonal", "2026-09-01"], ["heating", "2026-06-29"], ["daily", "2026-08-05"]]) {
      await page.locator('[data-archive-kind="' + kind + '"]').click();
      await page.waitForURL(`${baseURL}${prefix}${kind}/${date}.html`, {waitUntil: "networkidle"});
      assert.equal(await page.locator(".archive-picker").getAttribute("open"), null);
      assert.equal(await page.locator('[data-archive-kind="' + kind + '"]').getAttribute("aria-selected"), "true");
      await page.locator(".archive-picker > summary").click();
      assert.equal(await page.locator(kind === "daily" ? ".archive-day.available" : ".archive-periods a").count(), kind === "heating" ? 1 : 3);
    }
  }

  // Long-period arrows must follow published neighbours, skipping missing periods.
  for (const prefix of ["/", "/za/"]) {
    await page.setViewportSize({width: prefix === "/" ? 1280 : 390, height: 900});
    for (const [kind, dates] of [
      ["weekly", ["2026-06-29", "2026-07-13", "2026-07-27"]],
      ["monthly", ["2026-04-01", "2026-06-01", "2026-07-01"]],
      ["seasonal", ["2025-09-01", "2026-03-01", "2026-09-01"]],
    ]) {
      const before = page.locator('[data-archive-action="previous"]');
      const after = page.locator('[data-archive-action="next"]');
      const newest = page.locator('[data-archive-action="latest"]');
      const url = date => `${baseURL}${prefix}${kind}/${date}.html`;
      await page.goto(url(dates[2]), {waitUntil: "networkidle"});
      assert.equal(await after.isDisabled(), true, `${kind}: newest has no next report`);
      assert.equal(await newest.textContent(), "Последний");
      for (const index of [1, 0]) {
        await before.click();
        await page.waitForURL(url(dates[index]), {waitUntil: "networkidle"});
      }
      assert.equal(await before.isDisabled(), true, `${kind}: oldest has no previous report`);
      for (const index of [1, 2]) {
        await after.click();
        await page.waitForURL(url(dates[index]), {waitUntil: "networkidle"});
      }
      await before.click();
      await page.waitForURL(url(dates[1]), {waitUntil: "networkidle"});
      await newest.click();
      await page.waitForURL(url(dates[2]), {waitUntil: "networkidle"});
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    }
  }
  await page.setViewportSize({width: 1280, height: 900});
  await page.route("**/reports.json", async route => {
    const response = await route.fetch();
    const manifest = await response.json();
    manifest.reports = manifest.reports.filter(item => item.kind !== "seasonal");
    await route.fulfill({response, json: manifest});
  });
  await page.goto(`${baseURL}/weekly/2026-07-27.html`, {waitUntil: "networkidle"});
  await page.locator('[data-archive-kind="seasonal"]').click();
  assert.equal(page.url(), `${baseURL}/weekly/2026-07-27.html`, "empty kind keeps current report");
  assert.equal(await page.locator('[data-archive-kind="weekly"]').getAttribute("aria-selected"), "true");
  assert.equal(await page.locator(".archive-picker").getAttribute("open"), null);
  assert.match(await page.locator(".archive-status").textContent(), /Нет опубликованных отчётов/);
  await page.unroute("**/reports.json");

  await page.goto(`${baseURL}/daily/2026-08-05.html`, { waitUntil: "networkidle" });
  assert.equal(await page.locator('.target-band-note').count(), 1);
  assert.equal(await page.locator('.overview > .target-band-note').isVisible(), true);
  assert.match(await page.locator('.target-band-note').textContent(), /±0,5 °C/);
  const gasCard = page.locator("#metrics .gas-period-card");
  await gasCard.waitFor();
  assert.match(await gasCard.textContent(), /Расход газа за период/);
  assert.match(await gasCard.textContent(), /12,30 м³/);
  assert.equal(await page.locator('.overview .gas-period-card').count(), 0);
  assert.match(await page.locator('.gas-reliability').textContent(), /ошибка проверки 12% · интервалов: 3/);
  assert.doesNotMatch(await gasCard.textContent(), /Индекс надёжности/);
  assert.match(await gasCard.textContent(), /заранее исключили из обучения/);
  assert.match(await gasCard.textContent(), /Модель: gas-browser-1/);
  const freshnessNotice = page.locator('p.gas-period-stale');
  assert.equal(await freshnessNotice.count(), 1);
  assert.match(await freshnessNotice.textContent(), /Расчёт расхода газа обновлён после AI-ответа/);
  assert.equal(await gasCard.locator('.gas-period-stale').count(), 0);
  for (const [kind, date, marker] of [["weekly", "2026-07-27", "измерено"],
    ["monthly", "2026-07-01", "экстраполировано"], ["seasonal", "2026-09-01", "оценено"]]) {
    await page.goto(`${baseURL}/${kind}/${date}.html`, {waitUntil: "networkidle"});
    const periodGas = page.locator(".gas-period-card");
    await periodGas.waitFor();
    assert.match(await periodGas.textContent(), new RegExp(marker));
    assert.match(await periodGas.textContent(), /Покрытие/);
  }
  await page.goto(`${baseURL}/daily/2026-08-05.html`, { waitUntil: "networkidle" });
  await page.locator("[data-regeneration-status] > summary").click();
  const questionBox = page.locator(".counterfactual-question");
  const buttonBox = page.locator(".regenerate-report");
  const desktopGeometry = await page.evaluate(() => {
    const question = document.querySelector(".counterfactual-question").getBoundingClientRect();
    const button = document.querySelector(".regenerate-report").getBoundingClientRect();
    return {questionWidth: question.width, questionHeight: question.height,
      buttonTop: button.top, questionTop: question.top, buttonLeft: button.left,
      questionRight: question.right};
  });
  assert.ok(desktopGeometry.questionWidth >= 300, "desktop question field remains readable");
  assert.ok(desktopGeometry.questionHeight >= 60, "question field has a usable height");
  assert.ok(desktopGeometry.buttonTop >= desktopGeometry.questionTop, "button aligns with question row");
  assert.ok(desktopGeometry.buttonLeft >= desktopGeometry.questionRight - 1, "button does not overlap field");
  await page.setViewportSize({width: 390, height: 844});
  const mobileGeometry = await page.evaluate(() => {
    const question = document.querySelector(".counterfactual-question").getBoundingClientRect();
    const button = document.querySelector(".regenerate-report").getBoundingClientRect();
    const root = document.querySelector(".report-regeneration").getBoundingClientRect();
    return {questionWidth: question.width, rootWidth: root.width, questionBottom: question.bottom,
      buttonTop: button.top, buttonWidth: button.width};
  });
  assert.ok(mobileGeometry.questionWidth >= mobileGeometry.rootWidth - 2, "mobile question uses full width");
  assert.ok(mobileGeometry.buttonTop >= mobileGeometry.questionBottom, "mobile button follows field");
  assert.ok(mobileGeometry.buttonWidth >= mobileGeometry.rootWidth - 2, "mobile button uses full width");
  await page.setViewportSize({width: 1280, height: 900});
  assert.match(await page.locator(".reasoning-item.hypothesis").textContent(), /Синтетическая гипотеза <unsafe>/);
  assert.match(await page.locator(".reasoning-item.hypothesis").textContent(), /неподтверждённая ссылка/);
  assert.equal(await page.locator(".reasoning-item unsafe").count(), 0);
  const ownerForm = page.locator("[data-owner-forms]");
  await ownerForm.waitFor();
  const dayFiveReportId = await ownerForm.getAttribute("data-report-id");
  assert.equal(await ownerForm.getAttribute("data-device-id"), "browser-synthetic-device");
  assert.equal(await ownerForm.locator("[data-field=installation_notes] input").inputValue(), "<b>synthetic owner note</b>");
  assert.equal(await ownerForm.locator("[data-field=installation_notes] b").count(), 0, "owner text is not interpreted as HTML");
  await ownerForm.locator(".owner-equipment > summary").click();
  assert.equal(await ownerForm.locator('.owner-tristate').count(), 0);
  const sizes = await ownerForm.locator('.owner-reset, .owner-field input').evaluateAll(nodes =>
    nodes.filter(n => n.getBoundingClientRect().height > 0).map(n => n.getBoundingClientRect().height));
  assert.ok(sizes.every(h => h <= 60), 'profile controls keep their natural height');
  const editGas = ownerForm.locator('[data-gas-edit]');
  await editGas.hover();
  const hoverColors = await editGas.evaluate(n => ({color:getComputedStyle(n).color, background:getComputedStyle(n).backgroundColor}));
  assert.equal(hoverColors.color, 'rgb(255, 255, 255)');
  assert.equal(hoverColors.background, 'rgb(57, 75, 96)');
  assert.equal(await page.locator('.kpi-grid > .kpi:not(.kpi-gas-strip)').count(), 6);
  assert.equal(await page.locator('.kpi-grid > .gas-kpi.kpi-gas-strip').count(), 1);
  assert.equal(await page.locator('.kpi-grid > .kpi-uptime-row').count(), 1);
  const kpiColumns = await page.locator('.kpi-grid').evaluate(grid => {
    const cells = [...grid.querySelectorAll(':scope > .kpi:not(.kpi-gas-strip)')]
      .map(n => n.getBoundingClientRect());
    return cells.length === 6
      && [0, 1, 2].every(i => Math.abs(cells[i + 3].x - cells[i].x) < 1)
      && [0, 1, 2].every(i => Math.abs(cells[i + 3].width - cells[i].width) < 1);
  });
  assert.equal(kpiColumns, true, 'second KPI row aligns with the temperature cards');
  const profileRequests = [];
  page.on("request", request => {
    if (request.method() === "PUT" && request.url().includes("/equipment/")) profileRequests.push(request.postDataJSON());
  });
  const autoAdapt = ownerForm.locator("[data-field=auto_adapt]");
  await autoAdapt.locator(".owner-unknown").selectOption("yes");
  await ownerForm.locator("[data-profile-save]").click();
  await ownerForm.locator("[data-profile-message]").filter({ hasText: "сохранён" }).waitFor();
  assert.deepEqual(Object.keys(profileRequests.at(-1).fields), ["auto_adapt", "auto_adapt_node"], "first save includes the default node");
  assert.equal(profileRequests.at(-1).fields.auto_adapt_node.value, "Рециркуляция ГВС");
  assert.equal(await ownerForm.locator("[data-field=auto_adapt_node] select").inputValue(), "Рециркуляция ГВС");
  for (const removed of ["gas_unit", "gas_source", "gas_applicability"]) {
    assert.equal(await ownerForm.locator(`[data-field=${removed}]`).count(), 0);
  }
  assert.equal(profileRequests.at(-1).fields.auto_adapt.value, true);
  await autoAdapt.locator(".owner-unknown").selectOption("no");
  await ownerForm.locator("[data-profile-save]").click();
  await ownerForm.locator("[data-profile-message]").filter({ hasText: "сохранён" }).waitFor();
  assert.equal(profileRequests.at(-1).fields.auto_adapt.value, false);
  assert.deepEqual(Object.keys(profileRequests.at(-1).fields), ["auto_adapt"], "saved node is not overwritten on unrelated changes");
  await autoAdapt.locator(".owner-reset").click();
  await ownerForm.locator("[data-profile-message]").filter({ hasText: "сброшено" }).waitFor();
  assert.equal((await context.request.get(`${baseURL}/api/equipment`)).status(), 200);

  const gasType = ownerForm.locator("[data-field=gas_type] select.owner-value");
  assert.equal(await gasType.inputValue(), "", "unknown gas is not silently defaulted");
  await gasType.selectOption("Природный газ (метан)");
  await ownerForm.locator("[data-profile-save]").click();
  await ownerForm.locator("[data-profile-message]").filter({ hasText: "сохранён" }).waitFor();
  assert.equal(profileRequests.at(-1).fields.gas_type.value, "Природный газ (метан)");
  const maximumGas = ownerForm.locator('[data-field=gas_max_m3h] input.owner-value');
  await maximumGas.fill('2,69');
  await ownerForm.locator('[data-profile-save]').click();
  await ownerForm.locator('[data-profile-message]').filter({hasText:'сохранён'}).waitFor();
  assert.equal(profileRequests.at(-1).fields.gas_max_m3h.value, 2.69);
  await page.waitForFunction(() => !document.querySelector('[data-gas-plausibility]').textContent.includes('ещё не указан'));
  const savedRequestCount = profileRequests.length;
  await maximumGas.fill('2,6.9');
  await ownerForm.locator('[data-profile-save]').click();
  await ownerForm.locator('[data-profile-message]').filter({hasText:'введите число'}).waitFor();
  assert.equal(profileRequests.length, savedRequestCount, 'invalid numeric input never clears saved value');
  await page.reload({ waitUntil: "networkidle" });
  assert.equal(await maximumGas.inputValue(), '2.69');
  assert.equal(await gasType.inputValue(), "Природный газ (метан)");
  await context.request.put(`${baseURL}/api/equipment/browser-synthetic-device`, {
    data: {fields: {gas_type: {value: "Исторический газ <custom>"}}},
  });
  await page.reload({ waitUntil: "networkidle" });
  assert.equal(await gasType.inputValue(), "Исторический газ <custom>", "legacy gas survives refresh");
  assert.equal(await gasType.locator("custom").count(), 0);

  const gas = ownerForm.locator("[data-owner-gas]");
  await gas.locator("[data-gas-edit]").click();
  await gas.locator("[name=gas-date]").fill("2026-08-05");
  await gas.locator("[name=gas-value]").fill("10");
  await gas.locator("[data-gas-save]").click();
  await gas.locator("[data-gas-message]").filter({ hasText: "сохранено" }).waitFor();
  const dayFiveGas = await context.request.get(`${baseURL}/api/reports/${encodeURIComponent(dayFiveReportId)}/gas`);
  assert.equal(dayFiveGas.status(), 200);
  assert.equal((await dayFiveGas.json()).reading.value_m3, "10");
  await page.goto(`${baseURL}/daily/2026-08-01.html`, { waitUntil: "networkidle" });
  const historicalGas = page.locator("[data-owner-gas]");
  const historicalReportId = await page.locator("[data-owner-forms]").getAttribute("data-report-id");
  await historicalGas.locator("[data-gas-edit]").click();
  await historicalGas.locator("[name=gas-value]").fill("5");
  await historicalGas.locator("[data-gas-save]").click();
  await historicalGas.locator("[data-gas-message]").filter({ hasText: "сохранено" }).waitFor();
  assert.equal((await (await context.request.get(`${baseURL}/api/reports/${encodeURIComponent(historicalReportId)}/gas`)).json()).reading.value_m3, "5");
  assert.equal((await (await context.request.get(`${baseURL}/api/reports/${encodeURIComponent(dayFiveReportId)}/gas`)).json()).reading.value_m3, "10", "different report days keep separate readings");
  await historicalGas.locator("[data-gas-edit]").click();
  await historicalGas.locator("[name=gas-value]").fill("12");
  await historicalGas.locator("[data-gas-save]").click();
  await historicalGas.locator("[data-gas-message]").filter({ hasText: /конфликт|conflict/i }).waitFor();
  await historicalGas.locator("[name=gas-reset]").check();
  await historicalGas.locator("[name=gas-value]").fill("0");
  await historicalGas.locator("[data-gas-save]").click();
  await historicalGas.locator("[data-gas-message]").filter({ hasText: "сохранено" }).waitFor();
  const resetGas = await (await context.request.get(`${baseURL}/api/reports/${encodeURIComponent(historicalReportId)}/gas`)).json();
  assert.match(resetGas.reading.meter_segment, /^reset:/, "reset creates a meter boundary");
  await historicalGas.locator("[data-gas-edit]").click();
  await historicalGas.locator("[data-gas-delete]").click();
  await historicalGas.locator("[data-gas-message]").filter({ hasText: "удалено" }).waitFor();
  assert.equal((await (await context.request.get(`${baseURL}/api/reports/${encodeURIComponent(historicalReportId)}/gas`)).json()).reading, null);

  // Owner gas actions keep the input on malformed/error responses and do not
  // depend on the optional edit control being present after a successful PUT.
  await page.goto(`${baseURL}/daily/2026-08-05.html`, { waitUntil: "networkidle" });
  const mockedGas = page.locator("[data-owner-gas]");
  const mockedReportId = await page.locator("[data-owner-forms]").getAttribute("data-report-id");
  const mockedGasUrl = `${baseURL}/api/reports/${encodeURIComponent(mockedReportId)}/gas`;
  const mockGasPut = async (status, body, contentType) => {
    await page.route(mockedGasUrl + "**", async route => {
      if (route.request().method() !== "PUT") return route.continue();
      await route.fulfill({ status, contentType, body });
    });
  };
  const finishMockGasPut = async () => page.unroute(mockedGasUrl + "**");
  await mockedGas.locator("[data-gas-edit]").click();
  await mockedGas.locator("[name=gas-date]").fill("2026-08-04");
  await mockedGas.locator("[name=gas-value]").fill("13");
  await mockGasPut(504, "<html>gateway timeout</html>", "text/html");
  await mockedGas.locator("[data-gas-save]").click();
  await mockedGas.locator("[data-gas-message]").filter({ hasText: "504" }).waitFor();
  const timeoutMessage = await mockedGas.locator("[data-gas-message]").textContent();
  assert.match(timeoutMessage, /504/);
  assert.doesNotMatch(timeoutMessage, /<html>|gateway timeout/);
  assert.equal(await mockedGas.locator("[name=gas-value]").inputValue(), "13");
  assert.equal(await mockedGas.locator("[name=gas-date]").inputValue(), "2026-08-04", "failed save preserves the selected date");
  await finishMockGasPut();

  await mockGasPut(422, JSON.stringify({ error: "Показание уже существует." }), "application/json");
  await mockedGas.locator("[data-gas-save]").click();
  await mockedGas.locator("[data-gas-message]").filter({ hasText: "Показание уже существует." }).waitFor();
  assert.equal(await mockedGas.locator("[data-gas-message]").textContent(), "Показание уже существует.");
  assert.equal(await mockedGas.locator("[name=gas-value]").inputValue(), "13");
  await finishMockGasPut();

  await mockGasPut(200, "not json", "text/plain");
  await mockedGas.locator("[data-gas-save]").click();
  await mockedGas.locator("[data-gas-message]").filter({ hasText: "Не удалось подтвердить сохранение или перезагрузить данные" }).waitFor();
  assert.match(await mockedGas.locator("[data-gas-message]").textContent(), /Не удалось подтвердить сохранение или перезагрузить данные/);
  assert.equal(await mockedGas.locator("[name=gas-value]").inputValue(), "13");
  await finishMockGasPut();

  await mockedGas.locator("[data-gas-edit]").evaluate(button => button.remove());
  await mockGasPut(200, JSON.stringify({selected_day: "2026-08-04", reading: { id: "mock-reading", day: "2026-08-04", value_m3: "13" }, readings: [], audit: [] }), "application/json");
  await mockedGas.locator("[data-gas-save]").click();
  await mockedGas.locator("[data-gas-message]").filter({ hasText: "Показание сохранено" }).waitFor();
  assert.match(await mockedGas.locator("[data-gas-message]").textContent(), /Показание сохранено.*Новые расчёты учтут изменение/);
  await finishMockGasPut();
  await mockedGas.locator("#gas-editor").evaluate(editor => { editor.open = true; });
  await mockGasPut(200, JSON.stringify({ reading: null, audit: [] }), "application/json");
  await mockedGas.locator("[data-gas-delete]").click();
  await mockedGas.locator("[data-gas-message]").filter({ hasText: "Показание удалено" }).waitFor();
  assert.match(await mockedGas.locator("[data-gas-message]").textContent(), /Показание удалено.*Новые расчёты учтут изменение/);
  await finishMockGasPut();

  await page.goto(`${baseURL}/latest.html`, { waitUntil: "networkidle" });
  assert.equal(await page.locator("[data-owner-forms][data-report-id]").count(), 1);
  const browserToday = await page.evaluate(() => {
    const now = new Date();
    return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
  });
  assert.equal(await page.locator("[data-owner-gas] [name=gas-date]").inputValue(), browserToday,
    "latest defaults to the browser's local current day");
  assert.equal(await page.locator("[data-owner-gas] [name=gas-value]").inputValue(), "",
    "latest does not present the report-day reading as today's reading");
  const latestGas = page.locator("[data-owner-gas]");
  await latestGas.locator("[data-gas-new]").click();
  await latestGas.locator("[name=gas-date]").fill(browserToday);
  await latestGas.locator("[name=gas-value]").fill("20");
  await latestGas.locator("[data-gas-save]").click();
  await latestGas.locator("[data-gas-message]").filter({ hasText: "сохранено" }).waitFor();
  const createdTodayGas = await (await context.request.get(`${baseURL}/api/reports/${encodeURIComponent(dayFiveReportId)}/gas?day=${browserToday}`)).json();
  await page.reload({ waitUntil: "networkidle" });
  const reloadedLatestGas = page.locator("[data-owner-gas]");
  assert.equal(await reloadedLatestGas.locator("[name=gas-date]").inputValue(), browserToday);
  await reloadedLatestGas.locator("[data-gas-edit]").click();
  await page.waitForFunction(() => document.querySelector('[data-owner-gas] [name=gas-value]').value === "20");
  assert.equal(await reloadedLatestGas.locator("[name=gas-value]").inputValue(), "20",
    "a reading for a day without a report persists after reload");
  await reloadedLatestGas.locator(".owner-gas-history > summary").click();
  await reloadedLatestGas.locator('[data-gas-reading][data-gas-day="2026-08-05"]').click();
  await reloadedLatestGas.locator("[name=gas-date]").waitFor({state: "visible"});
  await page.waitForFunction(() => document.querySelector('[data-owner-gas] [name=gas-date]').value === "2026-08-05");
  assert.equal(await reloadedLatestGas.locator("[name=gas-value]").inputValue(), "10",
    "editing a historical reading retains its saved date and value");
  await reloadedLatestGas.locator(`[data-gas-reading][data-gas-day="${browserToday}"]`).click();
  await page.waitForFunction(day => document.querySelector('[data-owner-gas] [name=gas-date]').value === day, browserToday);
  await reloadedLatestGas.locator("[name=gas-date]").fill("2026-08-06");
  await reloadedLatestGas.locator("[data-gas-save]").click();
  await reloadedLatestGas.locator("[data-gas-message]").filter({ hasText: "сохранено" }).waitFor();
  const movedGas = await (await context.request.get(`${baseURL}/api/reports/${encodeURIComponent(dayFiveReportId)}/gas?day=2026-08-06`)).json();
  const removedTodayGas = await (await context.request.get(`${baseURL}/api/reports/${encodeURIComponent(dayFiveReportId)}/gas?day=${browserToday}`)).json();
  assert.equal(movedGas.reading.value_m3, "20");
  assert.equal(movedGas.reading.id, createdTodayGas.reading.id, "move preserves the reading identity");
  assert.equal(removedTodayGas.reading, null, "move removes the old day rather than copying a reading");
  await reloadedLatestGas.locator('[data-gas-reading][data-gas-day="2026-08-06"]').click();
  await page.waitForFunction(() => document.querySelector('[data-owner-gas] [name=gas-date]').value === "2026-08-06");
  await reloadedLatestGas.locator("[name=gas-date]").fill("2026-08-05");
  await reloadedLatestGas.locator("[data-gas-save]").click();
  await reloadedLatestGas.locator("[data-gas-message]").filter({ hasText: /конфликт/i }).waitFor();
  assert.equal(await reloadedLatestGas.locator("[name=gas-date]").inputValue(), "2026-08-05");
  assert.equal(await reloadedLatestGas.locator("[name=gas-value]").inputValue(), "20");
  await reloadedLatestGas.locator("[data-gas-delete]").click();
  await reloadedLatestGas.locator("[data-gas-message]").filter({ hasText: "удалено" }).waitFor();
  const deletedMovedGas = await (await context.request.get(`${baseURL}/api/reports/${encodeURIComponent(dayFiveReportId)}/gas?day=2026-08-06`)).json();
  const retainedDayFiveGas = await (await context.request.get(`${baseURL}/api/reports/${encodeURIComponent(dayFiveReportId)}/gas?day=2026-08-05`)).json();
  assert.equal(deletedMovedGas.reading, null, "delete targets the saved row despite a pending date change");
  assert.equal(retainedDayFiveGas.reading.value_m3, "10", "failed move leaves the destination reading intact");
  await page.goto(`${baseURL}/daily/2026-08-03.html`, { waitUntil: "networkidle" });
  assert.equal(await page.locator("[data-owner-gas] [name=gas-date]").inputValue(), "2026-08-03",
    "a historical report defaults to its own date");
  await page.goto(`${baseURL}/latest.html`, { waitUntil: "networkidle" });
  const card = page.locator(".recommendation[data-recommendation-id]").first();
  await card.waitFor();
  const note = "Stage 1.8 browser feedback survives reload";
  await card.locator(".feedback-comment > summary").click();
  await card.locator(".feedback-note").fill(note);
  await card.locator(".feedback-experiment > summary").click();
  await card.locator('[data-experiment-field="category"]').selectOption("firmware_update");
  await card.locator('[data-experiment-field="parameter"]').fill("Прошивка контроллера");
  await card.locator('[data-experiment-field="before"]').fill("1.0");
  await card.locator('[data-experiment-field="after"]').fill("1.1");
  await card.locator('[data-experiment-field="performed_at"]').fill("2026-08-01T12:30");
  await card.locator('button[data-feedback-status="applied"]').click();
  await card.locator(".feedback-message").filter({ hasText: "сохранена" }).waitFor();
  await assert.match(await card.locator(".feedback-message").textContent(), /сохранена/i);
  await page.reload({ waitUntil: "networkidle" });
  await assert.equal(await page.locator(".recommendation .feedback-note").first().inputValue(), note);
  await assert.match(await page.locator(".recommendation .feedback-status").first().textContent(), /Выполнено/);

  await page.locator(".recommendation .feedback-comment > summary").first().click();
  await page.locator(".recommendation .feedback-note").first().fill(note + " edited");
  await page.locator(".recommendation [data-feedback-save-note]").first().click();
  await page.locator(".recommendation .feedback-message").first().filter({hasText:"сохранена"}).waitFor();
  await page.reload({waitUntil: "networkidle"});
  assert.equal(await page.locator(".recommendation .feedback-note").first().inputValue(), note + " edited");
  assert.equal(await page.locator('[data-experiment-field="category"]').first().inputValue(), "firmware_update");
  assert.equal(await page.locator('[data-experiment-field="before"]').first().inputValue(), "1.0");
  assert.equal(await page.locator('[data-experiment-field="after"]').first().inputValue(), "1.1");
  assert.match(await page.locator('[data-experiment-field="performed_at"]').first().inputValue(), /^2026-08-01T12:30/);
  assert.match(await page.locator(".recommendation .feedback-status").first().textContent(), /Выполнено/);

  await page.goto(`${baseURL}/latest.html`, { waitUntil: "networkidle" });
  const regenerate = page.locator(".regenerate-report");
  const counterfactual = page.locator(".counterfactual-question");
  let releaseInitialPoll;
  let notifyInitialPoll;
  const initialPollStarted = new Promise((resolve, reject) => {
    notifyInitialPoll = resolve;
    setTimeout(() => reject(new Error("initial regeneration poll did not start")), 10000);
  });
  let holdInitialPoll = true;
  await page.route("**/api/reports/*/regenerate", async route => {
    if (holdInitialPoll && route.request().method() === "GET") {
      holdInitialPoll = false;
      const response = await route.fetch();
      notifyInitialPoll();
      await new Promise(resolve => { releaseInitialPoll = resolve; });
      await route.fulfill({response});
      return;
    }
    await route.continue();
  });
  await page.locator("[data-regeneration-status] > summary").click();
  await regenerate.waitFor();
  await counterfactual.waitFor();
  await assert.equal(await counterfactual.getAttribute("maxlength"), "500");
  await initialPollStarted;
  const regenerationReload = page.waitForEvent("load", {timeout: 30000});
  const regenerationAccepted = page.waitForResponse(response =>
    response.request().method() === "POST" && response.url().includes("/regenerate")
  );
  await regenerate.click();
  await assert.equal(await regenerate.isDisabled(), true, "duplicate regeneration click is disabled while active");
  assert.equal((await regenerationAccepted).status(), 202);
  releaseInitialPoll();
  await regenerationReload;
  await page.unroute("**/api/reports/*/regenerate");
  await page.waitForLoadState("networkidle");
  await page.waitForURL("**/latest.html");
  await page.locator("[data-regeneration-status] > summary").click();
  await page.locator(".regenerate-report").waitFor();
  await page.locator("[data-owner-forms]").waitFor();
  assert.equal(await page.locator("[data-owner-gas] [name=gas-date]").inputValue(), browserToday);
  assert.equal(await page.locator("[data-owner-gas] [name=gas-value]").inputValue(), "",
    "regeneration does not relabel a historical reading as today's");
  const gasAfterRegeneration = await (await context.request.get(
    `${baseURL}/api/reports/${encodeURIComponent(dayFiveReportId)}/gas?day=2026-08-05`
  )).json();
  assert.equal(gasAfterRegeneration.reading.value_m3, "10", "dated gas reading survives regeneration");
  const regeneratedCard = page.locator(".recommendation[data-recommendation-id]").first();
  await regeneratedCard.locator(".feedback-comment > summary").click();
  await page.waitForFunction(expected => document.querySelector(
    ".recommendation[data-recommendation-id] .feedback-note"
  )?.value === expected, note + " edited");
  assert.equal(await page.locator(".recommendation .feedback-note").first().inputValue(), note + " edited", "feedback survives regeneration");

  await page.locator("#system-profile > summary").click();
  const seasons = page.locator('[data-field="season_boundaries"]');
  await seasons.waitFor({ state: "visible" });
  const seasonValues = {spring: "02-15", summer: "05-20", autumn: "08-25", winter: "11-30"};
  for (const [key, value] of Object.entries(seasonValues)) await seasons.locator(`[data-season="${key}"]`).fill(value);
  await page.locator("[data-profile-save]").click();
  await page.locator("[data-profile-message]").filter({hasText: "сохранён"}).waitFor();
  await page.reload({waitUntil: "networkidle"});
  for (const [key, value] of Object.entries(seasonValues)) assert.equal(await page.locator(`[data-season="${key}"]`).inputValue(), value);

  await page.goto(`${baseURL}/latest.html?debug=1`, {waitUntil: "networkidle"});
  assert.equal(await page.locator("#debug-toggle").isChecked(), true);
  await page.locator("#debug-toggle").uncheck();
  const legacy = await context.request.get(`${baseURL}/za/daily/2026-08-05.html`);
  assert.equal(legacy.status(), 200, "legacy /za archive remains reachable");
  const rootHealth = await context.request.get(`${baseURL}/api/health`);
  const legacyHealth = await context.request.get(`${baseURL}/za/api/health`);
  assert.equal(rootHealth.status(), 200);
  assert.equal(legacyHealth.status(), 200);

  const tariffEditor = page.locator('[data-owner-gas] #tariff-editor');
  assert.equal(await page.locator('#system-profile [data-tariff-edit]').count(), 0);
  await page.locator('[data-tariff-edit]').click();
  assert.equal(await tariffEditor.locator('[data-tariff-currency]').inputValue(), 'RUB');
  const plannedMonth = await tariffEditor.locator('[data-tariff-month]').inputValue();
  for (const price of ['8,01', '9']) {
    await tariffEditor.locator('[data-tariff-price]').fill(price);
    await tariffEditor.locator('[data-tariff-save]').click();
    await tariffEditor.locator('[data-tariff-message]').filter({hasText:'Тариф сохранён'}).waitFor();
  }
  const tariffs = (await (await context.request.get(`${baseURL}/api/gas-tariffs`)).json()).history;
  const planned = tariffs.find(item => item.effective_month === plannedMonth);
  assert.equal(planned.price, '9', 'last monthly price wins');
  assert.equal(planned.corrections.length, 1, 'previous price remains audited');
  await page.reload({waitUntil:'networkidle'});
  await page.locator('[data-tariff-edit]').click();
  await page.locator('[data-tariff-message]').filter({hasText:'История тарифов загружена'}).waitFor();
  assert.match(await page.locator('[data-tariff-planned]').textContent(), /9 RUB/);
  await page.setViewportSize({width:390,height:844});
  assert.equal(await page.locator('#tariff-editor').evaluate(node => node.open), true);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);

  await page.goto(`${baseURL}/za/daily/2026-08-05.html`, { waitUntil: "networkidle" });
  await page.locator('[data-archive-action="previous"]').click();
  await page.waitForURL("**/za/daily/2026-08-03.html");
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: "/tmp/zont-stage18-archive-mobile.png", fullPage: true });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
  await page.goto(baseURL + '/gas-layout.html', {waitUntil:'networkidle'});
  for (const width of [320, 390, 768, 916, 1280]) {
    await page.setViewportSize({width, height:900});
    const total = page.locator('.gas-kpi-total');
    assert.equal(await total.locator('.gas-kpi-value').first().textContent(), '9999,99 м³');
    assert.equal(await total.locator('.gas-kpi-money').textContent(), '· 99 999,99 руб.');
    const volume = await total.locator('.gas-kpi-value').first().boundingBox();
    const money = await total.locator('.gas-kpi-money').boundingBox();
    assert(volume.x + volume.width <= money.x || volume.y + volume.height <= money.y, 'values do not overlap');
    const rects = await total.locator('.gas-kpi-value').evaluateAll(elements => elements.map(el => {
      const range = document.createRange(); range.selectNodeContents(el);
      return [...range.getClientRects()].map(r => ({x:r.x, y:r.y, right:r.right}));
    }));
    assert(rects.every(lines => lines.length === 1), 'numbers and units stay on one line');
    const strip = await page.locator('.kpi-gas-strip').boundingBox();
    assert(strip.x >= 0 && strip.x + strip.width <= width, 'gas block fits viewport');
    assert(await page.locator('.kpi-gas-strip').evaluate(el => el.scrollWidth <= el.clientWidth), 'gas content fits block');
    assert(rects.flat().every(r => r.x >= strip.x && r.right <= strip.x + strip.width), 'gas values fit block');
    assert.match(await total.locator(':scope > span').textContent(), /Расход газа \(по счётчику\)/);
    assert.doesNotMatch(await page.locator('.gas-distribution-legend').textContent(), /руб/);
  }
  await page.goto(baseURL + '/season-comparison.html', {waitUntil:'networkidle'});
  for (const width of [390, 1280]) {
    await page.setViewportSize({width, height:900});
    const comparison = page.locator('.season-comparisons');
    const summary = page.locator('.season-summary');
    assert.equal(await summary.isVisible(), true);
    assert.equal(await summary.innerText(), 'Синтетический вывод ИИ за сезон. Осень стала теплее, но смена источника '
      + 'ограничивает сравнение средней температуры дома.');
    assert.equal(await page.getByRole('heading', {name:'Анализ ИИ за сезон'}).isVisible(), true);
    assert.match(await page.locator('.season-coverage').innerText(), /5 из 61 дней/);
    const climate = page.locator('.season-temperature [data-chart="climate"]');
    assert.equal(await climate.getByRole('img').isVisible(), true);
    assert.equal(await climate.locator('circle[data-role="control_temperature"]').count(), 4);
    assert.equal(await climate.locator('path[data-role="control_temperature"]').count(), 3,
      'missing day and new sensor create separate chart paths');
    assert.equal(await climate.locator('circle[data-role="target_temperature"]').count(), 1,
      'an isolated observed day is visible');
    const months = page.locator('.season-months');
    assert.equal(await months.getByRole('rowheader', {name:'Сентябрь 2026'}).isVisible(), true);
    assert.match(await months.innerText(), /Менялся источник/);
    assert.match(await months.innerText(), /22,90 м³ · 233,01 руб\./);
    const seasonGas = page.locator('.overview .kpi-gas-strip');
    assert.deepEqual(await seasonGas.locator('.gas-kpi-total strong .gas-kpi-value').allInnerTexts(),
      ['22,90 м³', '· 233,01 руб.']);
    assert.equal(await seasonGas.locator('.gas-distribution-bar > span').count(), 3);
    assert.equal(await page.locator('.gas-period-card').evaluate(node => node.open), false);
    assert.equal(await comparison.getByText('Прошлая осень', {exact:true}).isVisible(), true);
    assert.equal(await comparison.getByText('22.3', {exact:true}).isVisible(), true);
    assert.match(await comparison.textContent(), /Различается погода/);
    assert.equal(await page.getByText('Синтетическое наблюдение: в комнате стало теплее.', {exact:true}).isVisible(), true);
    assert.equal(await page.getByText('Синтетическое ограничение.', {exact:true}).isVisible(), false);
    const box = await comparison.boundingBox();
    const thermal = await page.locator('.thermal-system').boundingBox();
    assert(box.y + box.height <= thermal.y, 'season comparison precedes engineering details');
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.screenshot({path:`/tmp/zont-season-comparison-${width}.png`, fullPage:true});
  }
  await page.locator('.analysis-limitations summary').click();
  assert.equal(await page.getByText('Синтетическое ограничение.', {exact:true}).isVisible(), true);
} finally {
  await browser.close();
}
