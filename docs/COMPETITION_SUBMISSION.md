# DeskGreeter（松果 CAM 无人前台 AI 接待员）参赛投稿与面壁模型贡献说明

> 面向 **OpenBMB MiniCPM 火种计划 S2 · 智能硬件赛道** 评审材料整理  
> 仓库地址：`https://github.com/yangzhanyu1994/desk-greeter`  
> 说明：本文档仅包含公开结构与可复现说明，严禁写入任何 API Key、Webhook Token、OAuth 凭证、门店成本价或真实访客手机号。

---

## 1. 一句话作品介绍

**DeskGreeter** 是一台运行在 **松果 CAM（AX630C，1GB RAM）** 上的掌心级实体门店 AI 前台接待员：采用 **「板端 NPU 零消耗守门 + 面壁 MiniCPM-o-5.0 全双工视听接待 + 面壁 MiniCPM-V-4.7 拍照说价上新 + 面壁 VoxCPM2 本地迎宾 + 留资直连 AgentHand 给老板打 AI 电话」** 协同架构，帮助小微实体门店（已在 737 款真实 SKU 智能家居体验店真机跑通）解决前台空岗丢客、多 SKU 举物问价、防胡报价与留资漏跟进四大刚需痛点。

---

## 2. 面壁智能（OpenBMB）模型真实贡献证明

本作品并非“大模型套壳聊天”，而是让面壁多模态与语音模型**真实承担感知、判断、语音播报、工具决策与结构化知识生产**五个关键环节：

| 模型 ID | 调用方式与代码落点 | 真实承担的核心能力与决策作用 | 已完成的真机/代码可核验证据 |
| :--- | :--- | :--- | :--- |
| **`MiniCPM-o-5.0`**（全双工视频 + 语音） | 松果 CAM 官方 `o5-harness-rs` 驱动（`mode: "omni"`, `omniMode: "video"`, `protocolVersion: "5"`），自动配置合成见 `greeter/o5_config_gen.py` | 1. **多模态实物感知**：实时看懂顾客举起的带包装或无文字商品，看不清时主动语音引导拿近/放远；<br>2. **可打断自然接待**：全双工口播 + 播报期麦克风门控防自打断；<br>3. **自主工具决策**：自主调用 5 个本地 HTTP 工具（`lookup_catalog` 查 737 款商品精准报价、`get_shop_info`、`save_lead` 留资落库并外呼、`notify_owner`、`end_session`）；<br>4. **防胡报价红线**：未标价项拒绝瞎编，引导留资核价。 | - 真机连续举起「语音伴侣 H1（299元）→ 门窗传感器 T1（129元）→ 网关 M200（499元）」及自录无文字「磁吸手机支架（45元）」全部精准命中并触发补光灯连闪 2 次 + 2.4" 屏出图<br>- 真机 `save_lead` 落库并成功触发外呼、`end_session` 3 秒平滑退待机 |
| **`MiniCPM-V-4.7-35B-A3B`**（视觉理解与单品/价目表建库） | 面壁 MAP API（`https://api.modelbest.cn/v1/chat/completions`），代码见 `greeter/ocr_importer.py`（`describe_product_from_image` / `import_catalog_from_image`） | 1. **「拍照说价 · 10 秒上新」**：店长用手机对着无文字实物拍照并口述价格，自动提取品类/颜色/形状/材质外观词写入 `aliases` 与 `highlights`；<br>2. **「拍价目表 OCR 建库」**：拍实体菜单/价目表批量解析为结构化商品数组，无标价项强制标“待确认”。 | - 真机实测手机端拍照说价入库无文字单品「磁吸手机支架（45元 · 紧张）」，随后在松果 CAM 前举物秒认命中 |
| **`VoxCPM2`**（中文自然语音合成） | 面壁 MAP API（`/v1/audio/speech`，自动修补流式 SSE WAV 头），代码见 `greeter/ocr_importer.py`（`synthesize_speech_wav`）与 `main.py` | **零延迟本地迎宾播报**：预先将门店欢迎语合成并缓存为本地 `data/welcome_<hash>.wav`，顾客走近唤醒瞬间直接经 `aplay -D plughw:0,1` 播报迎宾语再交接声卡给 O5；同时驱动 `:8088` 网页管理台模拟接待员语音播报。 | - 真机实测走近闪灯 1 次后立刻清晰播报迎宾语，随后无缝切入 O5 全双工对话 |
| **`MiniCPM5-15B-A2.5B`**（轻量文本对话） | 面壁 MAP API，代码见 `greeter/ocr_importer.py`（`chat_reception_reply`） | 驱动 `:8088` 移动端管理台中的「模拟接待员 · 语音 + 拍照实测」功能，支持相似型号歧义追问与多款式齐全列举。 | - 35/35 单元测试含歧义追问与视觉上下文锚定断言全通过，管理台实测可用 |

---

## 3. 松果 CAM 硬件与端云协同工程亮点

1. **严守 1GB RAM 红线（全栈零第三方依赖）**：
   - 后台服务（Web 管理台 + 5 个 O5 HTTP 工具 + SQLite + 多通道通知器）纯 Python 标准库实现，常驻内存 `<= 30 MB`（真机运行期可用内存约 `307 MB / 447 MB`，SoC 温度 `~40–49°C`）；
   - 737 款真实 SKU 的 SQLite 数据库不足 `300 KB`（检索耗时 `< 1 ms`），724+ 张离线 `256px` 核对图仅 `~4.7 MB`。
2. **「声 · 光 · 电 · 屏」完整硬件交互体验**：
   - 待机期仅在 AX630C NPU 本地跑 `YOLO11n`（近距框面积 `>= 12%` 且停留 `>= 1.5s` 才唤醒），过道行人 0 误触发、0 云端消耗；
   - 走近唤醒闪灯 1 次 + 本地 `VoxCPM2` 迎宾；识别命中商品时后台线程触发板载补光灯（B25 PWM）连闪 2 次，2.4" 屏同步切出「已识别商品」品名、标价、卖点与 `176x176` 本地实拍图。
3. **深度适配 MaixCAM2 底层系统（真机排雷实录）**：
   - **桌面 `launcher.service` cgroup 逃逸与恢复**：启动时主动脱离 `launcher.service` cgroup，避免 `o5-harness-rs` 清理 `launcher_daemon` 时被 `systemd` 连带发 `SIGTERM` 导致黑屏，退出释放硬件后自动拉起桌面；
   - **空显示喂流防 VO 冲突**：通过 `greeter/noop_display_feeder.py` 接管 `device.displayFeederPath`，由主程序独占 2.4" 屏稳定展示商品图，彻底消除 `VO init failed`；
   - **防回声自打断与防误挂断**：实测校准 `outputVolume=14` + `micGateWhilePlaying=true` + `gateTailMs=350` + `residualEchoGuard=true`，并在活跃查货 5 秒内拦截无明确道别词的误挂断；
   - **商业防胡报与隐私隔离**：代码级型号词硬约束、裸泛词拦截、导入 Notion 时硬过滤「成本价」。
4. **脱离电脑的手机 AI 电话商机闭环**：
   - 在 `greeter/notifier.py` 实现 `agenthand` 通道：松果 CAM 经内置 Tailscale 私密直连手机端 **AgentHand MCP**，收到 `save_lead` 后自动调用 `call_dial` 给老板小手机打一通 AI 电话口播顾客姓名、联系方式与意向（内置 OAuth `refresh_token` 自动续期与凭据脱敏）。

---

## 4. 真机实测验收记录表

> 严格分层标注实测状态，以下数据均来自本机与松果 CAM（`modelbest-suite 1.1.14`）真实核验结果。

| 验收项 | 目标指标 | 当前状态 | 实测结果摘要 |
| :--- | :--- | :--- | :--- |
| 离线单元 + E2E + 静态红线 | 全通过、零 Emoji、零重依赖 | **已通过** | `35/35` unittest 全绿（含 AgentHand 拨号与 401 续期、型号硬约束、歧义追问）+ `simulate_o5.py` 全绿 |
| 板端预检与桌面图标启动 | 无报错进入待机、退出恢复桌面 | **真机已通过** | `tools/preflight.sh` 10 通过 / 0 失败；已修复桌面空参数与 `launcher.service` cgroup 退出问题 |
| 737 款真实 SKU 检索速度 | `< 50 ms` | **真机已通过** | 本地 SQLite 检索 `< 1 ms`，支持型号词硬约束与别名加权排序 |
| 走近自动唤醒 + 本地迎宾 | 闪灯 1 次 + 播报迎宾语再进 O5 | **真机已通过** | `YOLO11n` 停留 1.5s 唤醒 → B25 补光灯闪 1 次 → `plughw:0,1` 播放 `VoxCPM2` 迎宾语 → 稳定切入 O5 |
| 举实物识货 + 声光电屏联动 | 准确报真价、闪灯 2 次、屏显实物图 | **真机已通过** | 连续举起语音伴侣 H1（299元）、门窗传感器 T1（129元）、网关 M200（499元）均精准命中、连闪 2 次并上屏 |
| 手机端「拍照说价 · 10 秒上新」 | 无文字实物拍照说价入库并举物命中 | **真机已通过** | 手机拍无文字「磁吸手机支架（45元 · 紧张）」入库，随后松果 CAM 举物精准识别报真价 |
| 留资落库 + AgentHand AI 电话外呼 | 顾客留资后自动拨打老板小手机口播 | **真机已通过** | 真机对话连认三款产品并留资落库（`leads`），自动经 Tailnet 调 AgentHand `call_dial` 拨通老板小手机并清晰口播 |
| 道别/静音自动退待机与稳定性 | 平滑退回零消耗待机屏，无 VO 冲突 | **真机已通过** | `end_session` 3s 退待机、静音 35s 退待机；接入 `noop_display_feeder.py` 后运行期 0 次 `VO init failed` |

---

## 5. 演示视频与多行业复用说明

- **完整演示脚本**：见 [VIDEO_SCRIPT.md](file:///Users/myworkspace/.gemini/antigravity/scratch/desk-greeter/docs/VIDEO_SCRIPT.md)（覆盖痛点零消耗守门、走近唤醒与举物识货声光电屏四联动、拍照说价 10 秒上新、留资直连 AgentHand 给老板打 AI 电话、自动退待机与轻量架构、5 套行业预设实战场景、以及三步未来规划）。
- **多行业复用**：管理台内置 **5 套行业一键预设**（`智能家居体验店`、`零售体验店`、`咖啡烘焙`、`工作室展厅`、`自习室诊所`），1 分钟即可换店复用。

---

## 6. 投稿前脱敏自检清单

- [x] GitHub 仓库不含 `data/` 目录（`git ls-files data/` 为 `0`），已通过 `.gitignore` 严格隔离商品库、离线图、二维码、OAuth 凭证与本地留资；
- [x] 全仓库扫描无任何 `MODELBEST_API_KEY`、`o5_config.json` 密钥、Webhook Token、Tailnet 域名、配对码或真实手机号；
- [x] 代码级过滤门店「成本价」，仅保留公开零售标价；
- [x] GitHub 仓库已设为 `PUBLIC`，并已于 `908cbe8` 默认开启管理台隐私脱敏模式；
- [ ] 投稿前请在 AgentHand App 刷新此前截过图的配对码。

---

## 7. 2026-12-28 至 2026-12-29 增量能力与验证边界

> 本节记录最新 `main` 相对于上表初版（`35/35` 测试、`5` 工具）的增量更新，严格区分验证层级：

- **独立核价与老板双向通话回话（`57a6d57`，已上板真机验证）**：
  - `greeter/quotes.py` 严格按完整型号核价（`M2` 不串 `M200`、多候选 `H1` / `H1M` 追问、改价/下架失效）；
  - `greeter/owner_reply.py` 仅转达同一通电话中店长以「告诉客户」开头的公开服务安排，过滤回声、验证码与打折话术，无口令正确拦截为 `no_reply`；
  - 管理台「模型决策日志」看板与脱敏导出自动标注本次实际覆盖的模型与工具范围，不再留存 `<token:***xxxx>` 尾号。
- **全天候门店场景与交互加固（`40575f6`、`626b57d`、`6da5c66`，本机 `75/75` 单测与 `8/8` 模拟通过，待上板实测）**：
  - 新增第 6 工具 `run_shop_scene` 与 `greeter/aqara_mcp.py`（仅白名单 `open_shop` / `close_shop` 场景，Token 存板端私有 `data/aqara_mcp.json` 且永不回显）；
  - 闭店自动汇总**晚间留资盘点**（今日接待/留资、未通知待跟进清单、热问 Top 3、缺货未命中 Top 3），`:8088` 新增只读盘点卡片与一键复制脱敏日报；
  - 播报与打断加固：单次商品介绍收紧为 2–3 句、听到换品打断词立刻停旧看新、高音量下 `micDuckWhilePlaying=0.22` / `gateTailMs=550`、`end_session` 防误挂断护栏窗口提升至 `12.0s`。
