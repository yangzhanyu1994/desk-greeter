# 松果 CAM 回家 15 分钟实操验收清单

本清单面向首次在松果 CAM 真机上部署并验证 DeskGreeter，按顺序勾选即可完成端到端冒烟。

## 1. 硬件与供电稳定性排查（约 2 分钟）

- [ ] 使用稳定的 5V 电源与短数据线供电，避免电脑 USB 口瞬时掉压重启。
- [ ] 确认设备已连接门店/家庭同一局域网，记录屏幕显示的 `<CAM_IP>`。
- [ ] 通过 SSH 登录设备（`ssh root@<CAM_IP>`），确认磁盘可用空间与基础连通性正常。
- [ ] 如设备在桌面显示其他高占用前台应用，先退出后再开始预检。
- [ ] **清理板端旧应用并备份旧配置**（首次切换为 DeskGreeter 时执行，避免端口/配置冲突）：

```bash
ssh root@<CAM_IP> "test -f /root/o5_config.json && cp /root/o5_config.json /root/o5_config.bak.$(date +%Y%m%d) || true"
ssh root@<CAM_IP> "pkill -f 'homelens' 2>/dev/null || true; rm -rf /maixapp/apps/homelens && python3 /maixapp/apps/gen_app_info.py && sync"
```

## 2. 执行 preflight.sh 三项真机核验（约 2 分钟）

在开发机执行：

```bash
scp tools/preflight.sh root@<CAM_IP>:/tmp/preflight.sh
ssh root@<CAM_IP> "bash /tmp/preflight.sh"
```

逐项确认输出：

- [ ] `o5-harness-rs` 存在可执行，`--selftest` 或 `--help` 输出及日志路径符合预期。
- [ ] `/root/models/` 下存在可用 YOLO11n `.mud` 模型，且 `maix.nn` 可正常导入。
- [ ] `/root/o5_config.json` 脱敏核验通过（确认未打印明文 `apiKey`），鉴权配置有效。
- [ ] 查看附加状态：`free -m`（空闲内存）、CMM、SoC 温度、`/maixapp/modelbest/run/busy` 锁、`8088` 端口是否被占用、`bluetooth` 服务状态。

## 3. 一键部署（约 2 分钟）

```bash
./deploy.sh root@<CAM_IP>
# 如需把电脑端预导入的 Aqara 735 款产品知识库与离线图片一并同步上板：
./deploy.sh --with-data root@<CAM_IP>
```

- [ ] 脚本执行无报错，完成 `sync` 与 `python3 /maixapp/apps/gen_app_info.py`。
- [ ] 松果 CAM 桌面出现「DeskGreeter」应用图标（`icon.png` 显示清晰）。
- [ ] 点击启动应用，待机屏（640x480）正常显示店名、状态标签、引导语、底部 IP 与退出按钮，无方块字/乱码。

## 4. 手机配店、OCR 建库与通知测试（约 4 分钟）

同一局域网下用手机浏览器打开 `http://<CAM_IP>:8088`：

- [ ] 一键应用 1 套行业预设（零售/咖啡/展厅/自习室诊所），修改店名并保存。
- [ ] 上传老板微信二维码 PNG，确认页面预览正常且板端待机屏右侧显示居中二维码。
- [ ] 如已配置 `MODELBEST_API_KEY`，拍照上传价目表测试 OCR 导入并核对商品价格；无 Key 时手动新增 2-3 条测试商品。
- [ ] 配置飞书/企微/钉钉 Webhook，点击「发送测试通知」，确认手机端收到测试卡片。
- [ ] 确认板端待机屏刷新出最新店名、状态标签与营业信息。

## 5. 10 轮完整迎宾演练（约 4 分钟）

- [ ] 第 1-2 轮（手动触屏）：点击右下角「点击咨询」，确认摄像头释放后顺利唤醒 O5，语音问候正常，说完再见后约 3 秒自动回到待机屏。
- [ ] 第 3-4 轮（防胡报价）：询问已录入商品价格（应如实回答）；询问未录入商品价格（应说明需向老板确认并引导留资）。
- [ ] 第 5-6 轮（留资与通知）：口头留下姓名与手机号，确认管理台「今日留资」新增记录且老板端收到推送；连续触发同类提醒确认 60s 防刷屏生效。
- [ ] 第 7-8 轮（近距感应 vs 远距过道）：在近距正前方停留 1.5s 以上确认唤醒；在远距经过确认不误触发；会话结束后 5s 冷却期内不重触发。
- [ ] 第 9 轮（静音超时/热更新）：唤醒后不说话，确认约 35s 自动退出回待机；在手机端调整 `output_volume` 或 `hold_seconds` 后确认退出后自动同步落盘。
- [ ] 第 10 轮（导出与看板）：在手机端点击导出 CSV，确认 Excel/WPS 打开中文不乱码（UTF-8 BOM）；确认今日会话数与留资数准确。

### 新版核价与回话专项验收

使用测试商品库和同意接听的测试号码。先确认新 O5 配置含 `quote_verified` 与 `owner_reply_status`，并确认两个外呼工具的超时均为 90 秒。以下项目需分别记录屏幕、实际听到的话和工具状态。

- [ ] 库里仅有 M200，先询问 M200 再问 M2。第二次不报价格，商品卡消失。分别用近距离举物和口述验证。
- [ ] 同时录入语音伴侣 H1、墙壁开关 H1 和 H1M，设置不同价格。仅说 H1 时追问，带品名时正确区分，读出的单位与标价一致。
- [ ] 管理台模拟接待生成回复时修改标价或下架商品。旧价格不应出现在结果里，重新查询后才读最新价。
- [ ] 分别通过留资和紧急呼叫测试。店长说“告诉客户，下午三点可以上门”。顾客应只听到一次转告，屏幕应出现同一句话。再测说完立刻挂断和等待 35 秒后答复。
- [ ] 通话进行时不得使用实时转写提前转达。三点改四点仅在通话结束后转达最后一次明确授权，撤销和换客不能泄露旧时间。核对手机最终记录及 70 秒总等待上限。
- [ ] 分别测试未接、只说“知道了”、夹带验证码或折扣、说错后及时改口。不得把未确认说成已预约，不应复述无关内容或重复外呼。
- [ ] 等待中按退出，再开始下一位顾客的会话。上一通电话的回复不能出现在下一次接待。核查回话追踪只含结果状态，不含转写和完整号码。

## 6. 日志抓取与回滚方案（约 1 分钟）

### 抓取排障日志（如遇到异常）

```bash
ssh root@<CAM_IP> "ls -lh /maixapp/apps/desk_greeter/data/ /root/o5_config.json /maixapp/modelbest/run/busy 2>&1"
ssh root@<CAM_IP> "tail -n 120 /maixapp/modelbest/current/apps/map_omni_cam2/o5_harness_rs.log 2>&1 || true"
ssh root@<CAM_IP> "ps | grep -E 'desk_greeter|o5-harness-rs' | grep -v grep"
```

注意：分享日志或截图前务必遮蔽 `apiKey`、Webhook URL 及访客手机号等敏感信息。

### 快速回滚 / 退出清理

- [ ] 常规退出：点击待机屏底部「退出」按钮，确认自动清理自己写入的 `/maixapp/modelbest/run/busy` 锁。
- [ ] 如需临时停用应用：

```bash
ssh root@<CAM_IP> "pkill -f 'desk_greeter/main.py' 2>/dev/null || true"
ssh root@<CAM_IP> "pkill -f 'o5-harness-rs' 2>/dev/null || true"
```

- [ ] 如需彻底卸载桌面图标（不影响原有 `/root/o5_config.json` 鉴权字段）：

```bash
ssh root@<CAM_IP> "rm -rf /maixapp/apps/desk_greeter && python3 /maixapp/apps/gen_app_info.py && sync"
```
