# DeskGreeter 无人前台 AI 接待员

面向松果 CAM（1GB RAM 嵌入式 Linux）的轻量级桌面无人前台迎宾应用，纯 Python 标准库实现，零第三方强依赖。

## 架构概要

采用「待机守门进程 + O5 实时语音视频会话」双态切换架构：

- **待机守门态（STANDBY）**：640x480 触屏展示店名、状态标签、引导语与老板微信二维码；本地低帧率检测近距停留人形（或手动触屏 / Web 触发）。
- **激活接待态（ACTIVE）**：释放摄像头（`close -> del -> gc.collect -> 0.4s`）后拉起 `o5-harness-rs --headless`，通过本地 `127.0.0.1:8088/api/tools/*` 提供 5 个 HTTP 工具（查价、店务、留资、通知、结束会话）。
- **移动端管理台**：局域网手机浏览器访问 `http://<设备IP>:8088`，支持 4 套行业预设、拍照 OCR 建库、二维码上传、飞书/企微/钉钉/通用 Webhook 通知配置、参数热更新、今日看板与 CSV 导出。
- **安全与红线**：`o5_config.json` 原子写入且保留原有 `apiKey`；`ACTIVE` 态改配置自动延迟到 `pending_sync`；内置防胡报价提示词与 60s 通知防刷屏限流；全链路不含 Emoji，兼容板载 `SourceHanSansCN` 字体。

## 目录结构

```text
desk-greeter/
  app.yaml                 # MaixPy 桌面应用清单
  icon.png                 # 桌面应用图标（128x128）
  deploy.sh                # 一键部署到松果 CAM 的脚本
  main.py                  # 板端主入口（含 OTA busy 锁与双态调度）
  run_local.py             # 电脑端零设备本地联调入口
  greeter/
    __init__.py
    storage.py             # SQLite 四表存储（WAL、检索、统计、BOM CSV）
    presets.py             # 4 套行业预设（零售/咖啡/展厅/自习室诊所）
    notifier.py            # 多通道 Webhook 通知与 60s 防刷屏
    o5_config_gen.py       # o5_config.json 安全合成、MCP 预留与原子同步
    ocr_importer.py        # 价目表/菜单拍照 OCR 导入与 JSON 解析
    web_server.py          # 8088 零依赖 Web 管理台与 5 个 O5 HTTP 工具
    guard_logic.py         # 近距人形停留检测与状态机
    supervisor.py          # o5-harness-rs 生命周期与静音/硬上限监督
    board_ui.py            # 640x480 触屏迎宾待机 UI
  tools/
    preflight.sh           # 板端部署前环境与三项真机冒烟核验脚本
    simulate_o5.py         # 本机零设备 O5 全流程模拟验收脚本
  tests/
    test_greeter.py        # 纯 unittest 全量单元/E2E/红线检查测试
  docs/
    HOME_TEST_CHECKLIST.md # 回家拿到松果 CAM 后的 15 分钟实操清单
```

## 电脑端零设备联调

```bash
# 1. 运行全量单元测试与静态红线检查
python3 -m unittest discover -s tests -v

# 2. 启动本地 Web 管理台（默认 0.0.0.0:8088，使用独立数据目录）
python3 run_local.py --port 8088 --data-dir ./data

# 3. 零设备模拟 O5 完整工具调用链（自动拉起临时服务）
python3 tools/simulate_o5.py

# 4. 或指向已启动的本地服务验证
python3 tools/simulate_o5.py --url http://127.0.0.1:8088
```

若需测试价目表拍照 OCR 导入，请在环境变量中提供 `MODELBEST_API_KEY`（不要将 Key 写入仓库）：

```bash
export MODELBEST_API_KEY="your-key-here"
python3 run_local.py --port 8088
```

## 板端部署（松果 CAM）

```bash
# 1. 在板端执行部署前预检（核验 O5、YOLO 模型、脱敏配置与系统状态）
scp tools/preflight.sh root@<CAM_IP>:/tmp/preflight.sh
ssh root@<CAM_IP> "bash /tmp/preflight.sh"

# 2. 一键部署应用并刷新 MaixPy 桌面
./deploy.sh root@<CAM_IP>
```

详细回家实操步骤请参见 [HOME_TEST_CHECKLIST.md](file:///Users/myworkspace/.gemini/antigravity/scratch/desk-greeter/docs/HOME_TEST_CHECKLIST.md)。
