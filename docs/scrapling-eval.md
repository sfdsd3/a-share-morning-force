# Scrapling 接入早盘 Top10 项目评估

日期：2026-12-04（周五收盘后实测，数据为当日全天口径）
结论先行：**值得接入，只接一段** —— 用 Scrapling Fetcher 替换降级路线里的「同花顺预筛」抓取层；
东财主源、腾讯逐只资金流、新浪行情都是纯 API，Scrapling 不适用或无明显收益，不要动。

## 1. 安装结果

- 新建独立 venv：`~/workspace/github-playground/.venv-scrapling`（未动 `.venv-ak`）
- `pip install scrapling` + `pip install "scrapling[fetchers]"` 成功
  - scrapling **0.5.2**，curl_cffi 0.17.0，playwright 1.65.3，patchright 1.64.4
- 浏览器组件：`scrapling install` 下载 Chromium 被本机运行时策略拦截
  （CDN 返回 403 policy_denied：禁止下载无安全更新通道的 Chromium）。
  改用镜像自带沙箱 Chromium（`/opt/hatch/bin/hatch-chromium-sandbox`，
  经 `SCRAPLING_EXECUTABLE_PATH` 指定）能启动，但导航报
  `ERR_INTERNET_DISCONNECTED`（沙箱浏览器无外网）。
  → **StealthyFetcher 浏览器路线在本机当前环境不可用**，早盘 cron 同环境，大概率同样不可用。
  本评估的可用部分只依赖 Fetcher（curl_cffi），不依赖浏览器。

## 2. 基础测试

- 脚本 `scrapling_basic_test.py`：Fetcher 抓 https://example.com
  → status 200，标题 "Example Domain" 正确提取，耗时 1.06s。管道通。

## 3. 现状数据源梳理（morning_force.py）

| 段 | 数据源 | 类型 | Scrapling 适用性 |
|---|---|---|---|
| 主源 | AKShare → 东财 push2 资金流排名 | JSON API | 不适用（且限流是服务端问题） |
| 行情 | AKShare → 新浪全市场 spot | API | 无收益 |
| 量比 | 腾讯 gtimg 批量接口 | API | 无收益（已批量） |
| 预筛 | AKShare → 同花顺 ggzjl 网页 ajax | **网页型** | **适用，见 §4** |
| 补明细 | 腾讯 QQ Finance 资金流逐只 API（150 只并发 24） | JSON API | 边际（见 §6） |

同花顺预筛现状（读 AKShare 源码确认）：请求
`http://data.10jqka.com.cn/funds/ggzjl/field/zdf/order/desc/page/{n}/ajax/1/free/1/`，
必须带 `hexin-v` 反爬令牌（ths.js 逆向生成）；AKShare 的做法是
**先取总页数（实测 105 页 × 50 只），再逐页重复 [MiniRacer 跑 JS 生成令牌 + requests 请求 + bs4 解析]，全程串行**。

## 4. 真实目标测试（同花顺 ggzjl，全天共 8 个请求，收盘后数据）

基线（复刻 AKShare 单页，实测）：JS 生成令牌 0.08s + 请求 1.27s + 解析 0.20s
= **1.55s/页**；105 页串行推算 ≈ **163s ≈ 2.7 分钟**（仅预筛一段；
降级路线总时长约 7 分钟，其余约 4 分钟在腾讯逐只补明细）。

Scrapling 实测（脚本 `scrapling_ths_test.py` / `scrapling_ths_reuse_test.py`）：

1. Fetcher 裸抓 ajax（不带令牌）→ **401，空内容**。令牌校验真实存在，绕不过。
2. Fetcher 抓人类页面 `https://data.10jqka.com.cn/funds/ggzjl/` → 200，1.00s，
   服务端渲染含第 1 页 50 行 + page_info '1/105'。但第 2 页起仍需令牌。
3. **关键发现：令牌可复用**。本地用 AKShare 的 ths.js 逻辑生成 1 次令牌，
   Scrapling Fetcher 带同一令牌连抓第 2、3 页均 200、每页 50 行，
   耗时 0.92s / 0.74s。AKShare 每页重生成令牌是纯浪费。
4. 数据完整度：第 2 页首行代码/简称在 `<a>` 标签内（`a::text` 取到
   `002104 / 恒宝股份`），其余列（最新价 10.13、涨跌幅 6.97%、换手率 23.67%、
   流入 5.84亿、流出 8.98亿、净额 -3.14亿、成交额 14.86亿）齐全，
   与 AKShare 解析的是同一份 HTML，字段无缺失。
5. StealthyFetcher（沙箱 Chromium）→ 浏览器无外网，导航失败，见 §1。

耗时推算（只用实测单页数据推算，不编造）：
- Scrapling 串行：105 页 × 约 1.0s（请求 0.74–1.10s + lxml 解析）≈ **105s**
- Scrapling 4 并发（礼貌上限内）：≈ **30s**
- 即预筛一段：2.7 分钟 → **0.5–1.75 分钟**
- 降级路线总时长：约 7 分钟 → **约 4.5–5.5 分钟**（腾讯段不变时）
  想再快只能动腾讯段，Scrapling 帮不上大忙（见 §6）。

注意：预筛必须全量扫 105 页这一点改不了 —— 服务端按涨跌幅排序，
候选池要按 净额/成交额 在本地重排；未验证服务端是否支持按净额排序，
不在本次礼貌测试范围内乱试参数。

## 5. 风险

- **令牌维护**：hexin-v 的 ths.js 算法同花顺随时可换。缓解：令牌生成继续
  借用 AKShare 的 `_get_file_content_ths` + MiniRacer（跟随 AKShare 更新），
  Scrapling 只替换传输+解析层，不自研令牌算法。
- **限流/封禁**：对 data.10jqka.com.cn 并发抓 105 页可能触发 401/限流。
  缓解：并发 ≤4、页间小间隔、失败自动回退现有 AKShare 预筛路径。
- **令牌有效期**：实测同一令牌至少跨数分钟、连抓多页有效；若中途 401，
  重新生成一次再继续（补丁草案已含此逻辑）。
- **依赖隔离**：morning_force.py 跑在 `.venv-ak`，Scrapling 装在
  `.venv-scrapling`。不要把 scrapling 硬塞进 .venv-ak（lxml 等版本耦合未验），
  用子进程调用辅助脚本，零污染。
- **浏览器路线缺失**：本机无法用 StealthyFetcher；若将来同花顺升级到
  必须 JS 执行才能拿数据，Fetcher 路线会失效，届时需另寻环境。

## 6. 不建议接入的段

- 东财主源、新浪行情、腾讯量比：纯 API 且已批量/单请求，无收益。
- 腾讯逐只资金流（约 4 分钟的大头）：纯 JSON API，瓶颈是当前网络下
  单请求延迟 × 150 只，不是客户端解析。Scrapling AsyncFetcher 换过去
  理论上可省一点连接开销，但未实测、预计收益小，不值得为它改生产逻辑。
  真要压缩这段，应谈的是候选池从 150 再收窄或提高并发，与 Scrapling 无关。

## 7. 建议补丁草案（未应用，仅供评审）

思路：新增辅助脚本 `ths_prescreen_scrapling.py`（跑在 .venv-scrapling），
输出候选代码 JSON；`fetch_ths_prescreen` 先试子进程调用它，任何异常回退
现有 AKShare 实现。morning_force.py 改动仅限该函数头部加一段尝试逻辑：

```python
# --- 草案：fetch_ths_prescreen 开头插入 ---
try:
    import subprocess
    helper = os.path.join(BASE_DIR, "ths_prescreen_scrapling.py")
    venv_py = os.path.expanduser("~/workspace/github-playground/.venv-scrapling/bin/python")
    out = subprocess.run([venv_py, helper, "--top", str(top_n)],
                         capture_output=True, text=True, timeout=240)
    codes = json.loads(out.stdout.strip().splitlines()[-1])
    if codes:
        return codes
except Exception:
    pass  # 落回下方现有 AKShare 实现
# --- 草案结束，其后保持原 AKShare 逻辑不变 ---
```

辅助脚本要点：MiniRacer 生成令牌一次（import akshare 的
`_get_file_content_ths`，需在 .venv-scrapling 另装 akshare+py_mini_racer，
或把令牌生成挪到主进程生成后以参数传入——更轻，推荐后者）；
FetcherSession 带令牌 4 并发抓 105 页，401 时刷新令牌重试该页；
用 `table tbody tr` + `a::text` 取代码/简称，其余列按 td 文本解析，
复用现有 `parse_cn_amount` 口径与过滤条件，输出与现函数同结构。

## 9. 正式接入记录（2026-12-05 凌晨，用户已批准）

接入完成，方式与 §7 草案一致并有两处修正（见下）。原脚本备份：
`morning_force.py.bak-20261205`（同目录）。

实现要点：
- 新增辅助脚本 `ths_prescreen_scrapling.py`（跑 .venv-scrapling）：只负责
  抓取+解析，输出全部原始行 JSON；过滤/打分仍由 morning_force.py 原逻辑
  统一完成（单一口径，无漂移）。
- `fetch_ths_prescreen` 改为：先试 Scrapling 路线，任何异常打印日志并自动
  回退原 AKShare 实现；实际路线记入 `LAST_PRESCREEN_ROUTE` 并写进输出备注。
  腾讯补明细段、新浪行情段、打分与过滤逻辑未动。
- 运维/测试开关：`MORNING_FORCE_NO_SCRAPLING=1` 跳过 Scrapling 路线；
  `MORNING_FORCE_HEXINV_FORCE=<值>` 强制伪造令牌，用于回退验证。

**重要修正（推翻 §4 的“令牌可复用”结论）**：§4 只测了 2–3 页，未触限。
2026-12-05 全量实测发现：同一令牌用约 10 次后服务端开始间歇返回 401
（不是令牌过期，同令牌稍后偶能成功，属按令牌计的限流）；而**每页换一个
新令牌时 25/25 全部成功**——这正是 AKShare 逐页重新生成令牌的原因。
生产实现据此改为：主进程用 MiniRacer 一次批量生成 220 个令牌（实测
170 个仅需 0.2s）写入临时令牌池文件，辅助脚本每页/每次重试取一个新令牌，
4 并发抓 105 页，全程仅触发 1 次重试。

验证跑（2026-12-05 凌晨，--source tencent --proxy，数据为 2026-12-04 全天口径）：
- 预筛段：Scrapling 抓取 30–33s（整段含令牌生成+子进程约 34s）；
  AKShare 路线当晚实测 85.1s（评估日网络较慢时推算约 163s）。
- 预筛候选池对照：两条路线的 150 只候选**完全一致（含排序）**。
- 全程：Scrapling 路线 302s（约 5.0 分钟）；回退路线 350s（约 5.8 分钟，
  含强制失败浪费的约 15s）。评估日降级路线基线约 7 分钟（当晚网络偏慢，
  绝对值不可直接比；同晚对照以预筛段 34s vs 85s 为准）。
- 两次全程的 Top10 **代码、名次、合力分完全一致**（评分池均 67 只）：
  002578 闽发铝业 86.2、600335 国机汽车 85.5、002093 国脉科技 84.2、
  603112 华翔股份 81.8、601766 中国中车 77.2、601288 农业银行 75.5、
  600570 恒生电子 74.9、600033 福建高速 74.2、601006 大秦铁路 73.2、
  600519 贵州茅台 68.1。
- 回退验证：`MORNING_FORCE_HEXINV_FORCE=bogus-invalid-token` 强制 Scrapling
  路线失败（辅助脚本 401 退出码 3），主脚本日志记录失败原因后自动回退
  AKShare 并跑通全程，退出码 0。
- cron `a-share-morning-force-top10` 无需改动：其运行命令仍是
  `.venv-ak/bin/python morning_force.py --top 10`，脚本路径与入口未变，
  Scrapling 调用发生在脚本内部（子进程调 .venv-scrapling）。

## 8. 本次测试脚本清单（均在本目录）

- `scrapling_basic_test.py` — 基础管道（example.com）
- `scrapling_ths_test.py` — 裸抓 ajax 401 / 人类页面 SSR 第 1 页
- `scrapling_ths_reuse_test.py` — 令牌复用连抓第 2、3 页
- `scrapling_ths_stealth_test.py` — 浏览器路线（环境不可用，留档）
