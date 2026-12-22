# DeskGreeter｜松果 CAM 掌心 AI 门店前台接待员

面向 **松果 CAM（AX630C，1GB RAM）** 的实体门店无人前台 AI 接待系统。全栈后台采用 **纯 Python 标准库零第三方依赖**，常驻内存 `<= 30 MB`，已在真实智能家居体验店（737 款真实 SKU）跑通端云协同全链路闭环。

## 核心能力与亮点

- **端侧 NPU 零消耗守门（STANDBY）**：待机期仅在板端 NPU 运行本地 `YOLO11n` 检测近距停留人形（框面积 `>= 12%` 且停留 `>= 1.5s`），路人经过不误触发、**0 云端 Token 消耗**；2.4" 屏展示黑金门店待机界面、状态标签与老板二维码。
- **声 · 光 · 电 · 屏 四联动全双工接待（ACTIVE）**：
  - 走近唤醒时板载补光灯闪 1 次，先通过 `aplay` 播报本地缓存的 **面壁 `VoxCPM2`** 迎宾语，再无缝移交 **面壁 `MiniCPM-o-5.0`**（`o5-harness-rs`）进入全双工语音 + 视频实时接待；
  - 顾客举起商品时，画面模糊/反光/过远过近会主动语音引导拿近或放远；认准商品后回复「好的，我看到了，我帮您查一下」，同时 **补光灯连闪 2 次**、**2.4" 屏同步弹出离线商品图、品名、标价与核心卖点**；
  - 本地 SQLite 毫秒级检索（`< 1 ms`）+ **型号词硬约束** + 裸泛词拦截 + 播报期麦克风回声门控，杜绝错认型号、胡乱报价与长句自打断。
- **店长零门槛上新（拍照说价 + 价目表 OCR）**：局域网手机访问 `:8088` 黑金管理台，对着无包装/无文字新品拍照并口述价格，调用 **面壁 `MiniCPM-V-4.7-35B-A3B`** 10 秒提取视觉外观词并入库；同时支持拍纸质价目表 OCR 批量结构化建库。
- **无人值守商机闭环（AgentHand AI 电话 + 多通道推送）**：顾客留资（`save_lead`）或呼叫老板（`notify_owner`）后，松果 CAM 无需电脑转发，可通过内置私密网络直连手机端 **AgentHand MCP** 调用 `call_dial` 直接给老板小手机打一通 AI 电话口播客情（支持 OAuth `refresh_token` 自动续期），同时兼容飞书、企业微信、钉钉、PushPlus、Server酱与通用 Webhook。
- **多行业一键复用与稳定性护栏**：内置 **5 套行业一键预设**（智能家居体验店、零售体验店、咖啡烘焙、工作室展厅、自习室诊所）；实现桌面 `launcher.service` cgroup 逃逸与恢复、空显喂流（`noop_display_feeder.py` 防 VO 冲突）、OTA 防打断锁、道别 3 秒 / 静音 35 秒自动退待机与 5 秒防误挂断护栏。

## 模型矩阵

| 环节 | 模型 ID | 运行位置 | 作用 |
| :--- | :--- | :--- | :--- |
| 实时语音 + 视觉接待 | `MiniCPM-o-5.0` | 松果 CAM `o5-harness-rs` + 面壁 MAP | 全双工视听交互、举物识别、自主调用 5 个本地工具 |
| 拍照说价 & 价目表 OCR | `MiniCPM-V-4.7-35B-A3B` | 面壁 MAP API | 无文字单品视觉建档、纸质价目表结构化导入 |
| 本地迎宾语音合成 | `VoxCPM2` | 面壁 MAP API（本地 WAV 缓存） | 顾客走近零延迟迎宾播报、管理台模拟接待播报 |
| 待机人形检测守门 | `YOLO11n`（`.mud`） | 松果 CAM 板端 NPU 离线 | 近距停留唤醒、路人零误触零云端消耗 |
| 管理台模拟接待员对话 | `MiniCPM5-15B-A2.5B` | 面壁 MAP API | `:8088` 网页管理台文本/拍照问价实测 |

## 目录结构

```text
desk-greeter/
  app.yaml                     # MaixPy 桌面应用清单
  icon.png                     # 桌面应用图标（128x128）
  deploy.sh                    # 一键部署到松果 CAM 的脚本
  main.py                      # 板端主入口（cgroup 逃逸、补光灯、本地迎宾、双态调度）
  run_local.py                 # 电脑端零设备本地联调入口（支持 --https）
  greeter/
    __init__.py
    storage.py                 # SQLite 四表存储（WAL、型号硬约束检索、统计、BOM CSV）
    presets.py                 # 5 套行业预设（智能家居/零售/咖啡烘焙/工作室展厅/自习室诊所）
    notifier.py                # 多通道通知器（含 AgentHand call_dial 自动续期 + 60s 防刷屏）
    o5_config_gen.py           # o5_config.json 安全合成、回声门控与原子同步
    noop_display_feeder.py     # 空显示喂流进程（由主程序独占 2.4" 屏，避免 VO 冲突）
    ocr_importer.py            # 拍照说价、价目表 OCR、VoxCPM2 合成与模拟接待对话
    web_server.py              # 8088 零依赖黑金管理台与 5 个 O5 HTTP 工具
    guard_logic.py             # 近距人形停留检测与双态状态机
    supervisor.py              # o5-harness-rs 生命周期、静音超时与异常恢复监督
    board_ui.py                # 640x480 触屏黑金待机/已识别商品展示 UI
  tools/
    preflight.sh               # 板端部署前环境与硬件预检脚本
    simulate_o5.py             # 本机零设备 O5 全流程模拟验收脚本
  tests/
    test_greeter.py            # 纯 unittest 全量单元/E2E/红线检查测试（35 项）
  docs/
    COMPETITION_SUBMISSION.md  # 参赛投稿与面壁模型贡献/真机验收说明
    VIDEO_SCRIPT.md            # 完整产品演示视频分镜与口播脚本
    HOME_TEST_CHECKLIST.md     # 松果 CAM 真机实操验证清单
```

## 电脑端零设备联调与测试

```bash
# 1. 运行全量单元测试与静态红线检查（35/35）
python3 -m unittest discover -s tests -v

# 2. 启动本地 Web 管理台（默认 0.0.0.0:8088，使用独立数据目录）
python3 run_local.py --port 8088 --data-dir ./data

# 3. 零设备模拟 O5 完整工具调用链
python3 tools/simulate_o5.py
```

若需启用拍照说价、价目表 OCR 与 `VoxCPM2` 语音合成，请在环境变量中提供 `MODELBEST_API_KEY`（切勿将密钥写入仓库）：

```bash
export MODELBEST_API_KEY="your-key-here"
python3 run_local.py --port 8088
```

## 松果 CAM 板端部署

```bash
# 1. 在板端执行部署前预检
scp tools/preflight.sh root@<CAM_IP>:/tmp/preflight.sh
ssh root@<CAM_IP> "bash /tmp/preflight.sh"

# 2. 一键部署应用（自动刷新 MaixPy 桌面入口）
./deploy.sh root@<CAM_IP>
```

详细参赛说明与真机验收记录见 [COMPETITION_SUBMISSION.md](file:///Users/myworkspace/.gemini/antigravity/scratch/desk-greeter/docs/COMPETITION_SUBMISSION.md)。
