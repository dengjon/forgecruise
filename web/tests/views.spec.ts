import { test, expect, type Page } from "@playwright/test";
async function login(page: Page, token: string) {
  await page.goto("/");
  await expect(page).toHaveTitle("ForgeCruise · 方案评审");
  await page.getByLabel("个人令牌").fill(token);
  await page.keyboard.press("Enter");
  await expect(page.getByRole("navigation").getByRole("button")).toHaveCount(3);
}
async function fits(page: Page) {
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
}

test("双人协作、事件续传、并发冲突和绑定证据的整项验收", async ({
  browser,
  page,
}) => {
  const resumed = page.waitForRequest(
    (r) => r.url().includes("/events?") && r.headers()["last-event-id"] === "1",
  );
  await page.route(
    "**/v1/events?*",
    (route) =>
      route.fulfill({
        contentType: "text/event-stream",
        body: 'id: 0\nevent: snapshot\ndata: {"latest_seq":1}\n\nid: 1\nevent: Example\ndata: {}\n\n',
      }),
    { times: 1 },
  );
  await login(page, process.env.FORGECRUISE_TEST_ALICE!);
  await resumed;
  const other = await browser.newPage({
    viewport: { width: 360, height: 750 },
  });
  await login(other, process.env.FORGECRUISE_TEST_BOB!);
  const alice = (name: string) =>
    page.getByRole("button", { name, exact: true });
  const bob = (name: string) =>
    other.getByRole("button", { name, exact: true });
  await fits(other);
  await bob("编辑草稿").click();
  await other.getByLabel("标题", { exact: true }).fill("未保存的修改");
  await alice("编辑草稿").click();
  await page.getByLabel("标题", { exact: true }).fill("更新缓存失效策略");
  await alice("保存草稿").click();
  await expect(
    other.getByRole("heading", { name: "更新缓存失效策略" }),
  ).toHaveCount(1);
  await bob("保存草稿").click();
  await expect(other.getByRole("alert")).toContainText("412");
  await expect(other.getByLabel("标题", { exact: true })).toHaveValue(
    "未保存的修改",
  );
  await other.keyboard.press("Escape");
  await alice("提交评审").click();
  await alice("确认提交").click();
  await other.getByLabel("切换方案版本").selectOption("cache@r1");
  await bob("批准方案").click();
  await expect(other.getByRole("dialog")).toContainText("tests");
  await bob("确认批准并启动").click();
  await expect(other.getByRole("dialog")).toHaveCount(0);
  await bob("流水线态势").press("Enter");
  await bob("推进运行").click();
  await expect(other.getByRole("log")).toContainText("Ready");
  await fits(other);
  await bob("交付验收单").press("Enter");
  await other.getByText("C1 · 过期后回源", { exact: false }).first().click();
  await bob("查看原文").first().click();
  await expect(other.getByText(/diff --git/)).toBeVisible();
  await bob("按条款退回").click();
  await expect(bob("确认退回")).toBeDisabled();
  await other.keyboard.press("Escape");
  await fits(other);
  await bob("接受交付").click();
  const decision = other.waitForRequest((r) => r.url().endsWith("/decisions"));
  await bob("确认接受").click();
  const request = await decision;
  expect(request.headers()["if-match"]).toEqual(request.postDataJSON().digest);
  expect(request.headers()["idempotency-key"]).toBeTruthy();
  expect(request.headers()["x-forgecruise-actor"]).toBeUndefined();
  await expect(other.getByRole("dialog")).toHaveCount(0);
  await expect(other.getByText("已接受").first()).toBeVisible();
  await other.close();
});

test("新建、条款退回、权限限制与管理员增量授权", async ({ page, browser }) => {
  await login(page, process.env.FORGECRUISE_TEST_ALICE!);
  const alice = (name: string) =>
    page.getByRole("button", { name, exact: true });
  await alice("新建方案").click();
  await page.getByLabel("方案 ID").fill("retry-demo");
  await page.getByLabel("标题", { exact: true }).fill("重试次数限制");
  await page.getByLabel("条款标题").fill("限制重试次数");
  await page.getByLabel("指定验收人").fill("bob");
  await page.getByLabel("修复轮数", { exact: true }).fill("0");
  await alice("保存草稿").click();
  await expect(
    page.getByRole("heading", { name: "重试次数限制" }),
  ).toBeVisible();
  await alice("提交评审").click();
  await alice("确认提交").click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const other = await browser.newPage({
    viewport: { width: 360, height: 750 },
  });
  await login(other, process.env.FORGECRUISE_TEST_BOB!);
  const bob = (name: string) =>
    other.getByRole("button", { name, exact: true });
  await other.getByRole("button", { name: /重试次数限制/ }).click();
  await other.getByLabel("切换方案版本").selectOption("retry-demo@r1");
  await bob("批准方案").click();
  await bob("确认批准并启动").click();
  await bob("流水线态势").click();
  await other.getByRole("button", { name: /retry-demo@r1/ }).click();
  await bob("推进运行").click();
  await expect(other.getByRole("log")).toContainText("Ready");
  await bob("交付验收单").click();
  await other.getByRole("button", { name: /retry-demo@r1/ }).click();
  await bob("按条款退回").click();
  await other.getByRole("checkbox").check();
  await other.getByLabel("实际结果").fill("重试 4 次");
  await other.getByLabel("预期结果").fill("重试 2 次");
  await other.getByLabel("退回理由").fill("超出约定次数");
  await bob("确认退回").click();
  await expect(other.getByText("已退回")).toBeVisible();
  await alice("流水线态势").click();
  await page.getByRole("button", { name: /预算耗尽/ }).click();
  await expect(alice("确认恢复")).toHaveCount(0);
  await bob("流水线态势").click();
  await other.getByLabel("异常筛选").selectOption("budget_exhausted");
  await other.getByRole("button", { name: /预算耗尽/ }).click();
  await other.getByText(/增量授权/).click();
  await other.getByLabel("修复轮数", { exact: true }).fill("1");
  await other.getByLabel("处置理由").fill("补充一次修复额度");
  await fits(other);
  await bob("确认恢复").click();
  await expect(other.getByRole("dialog")).toHaveCount(0);
  await other.close();
});
