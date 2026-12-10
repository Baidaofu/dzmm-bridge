# dzmm-bridge

本地 OpenAI 兼容代理：把 [dzmm.ai](https://www.dzmm.ai) 的对话与生图能力，转换成标准 OpenAI 接口格式，供第三方工具（SillyTavern、OpenAI 客户端等）直接调用。

参照 [MiniTavernBridge](https://github.com/Baidaofu/MiniTavernBridge) 改造，**手动填入你自己的游客 cookie**，不自动注册、不过验证码、低速串行使用。

> 本项目仅供个人合法使用。请遵守 dzmm.ai 的服务条款，不要并发/大量调用。

## 产物

- **Windows**：`dzmm-bridge-windows.exe`（GUI 代理程序）
- **Android**：`dzmm-bridge-android.apk`（本地代理 App）

均在 GitHub Actions 构建，Release 页面可下载。

## 用法

### Windows
1. 双击运行 `dzmm-bridge-windows.exe`
2. 界面里“添加”粘贴你的 `sb-rls-auth-token`（`base64-` 开头），设为启用
3. 第三方工具配置：
   - Base URL / API 地址：`http://127.0.0.1:8787/v1`
   - API Key：任意非空字符串（本机代理不校验）
   - 模型名：`default`
4. token 由 cookie 自动刷新（约 1h），无需手动管理

界面“额度·生图·签到”面板可查看生图/搜索次数、积分，直接生图、每日签到。

### Android
安装 APK，在 App 里添加 cookie，启动本地代理服务，第三方工具连 App 显示的本地地址。

## 本地 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v1/models` | 模型列表 |
| POST | `/v1/chat/completions` | 对话（OpenAI 格式，支持 stream） |
| POST | `/v1/images/generations` | 生图（OpenAI 格式），body `{"prompt":"a cat","n":1}` |
| POST | `/v1/checkin` | 每日签到 + 自动领取可领积分任务 |
| POST | `/v1/checkin/all` | 签到+领奖（body `{"label":"号1"}`，不传则当前号） |
| GET | `/v1/quota` | 生图次数/搜索次数/积分 |
| GET | `/v1/accounts/detail` | 批量查所有号：永久积分/临时积分/生图次数；加 `?label=号1` 只查单个号 |
| POST | `/v1/accounts/probe` | 单号对话探测（body `{"label":"号1","text":"hi"}`），返回 HTTP 状态/回复/调用前后积分，诊断 402 |
| POST | `/v1/config/port` | 改监听端口（body `{"port":8787}`，重启生效） |
| GET | `/v1/status` | 状态（含配额） |
| GET | `/v1/images/get?url=...` | 图片下载代理 |

## v1.2.0 新增

- **单独测试账号**：GUI 加「测试选中号」按钮，只测选中的那一个号（token 有效性 + 永久/临时积分 + 生图/对话额度），失效号明确提示 HTTP 401 / 更换 cookie，无需再全量测额度。
- **402 诊断**：GUI 加「测对话(402诊断)」按钮 / API `POST /v1/accounts/probe`，对单号发一次极短输入，展示调用前后积分差，用来区分"余额真不足"与"输入过长预扣导致 402"。
- **积分精度修正**：Android 端积分从 `optInt` 改为 `optDouble`，小数积分（如 3.46）不再被截断成 3。
- 说明：dzmm 对话按**输入长度预扣积分**，余额不足直接返回 `402 QUOTA_EXHAUSTED`；酒馆会把人设+世界书+历史全塞进 messages，容易触发。建议缩短上下文或换高余额账号。

## v1.1.0 新增

- **多账号批量额度**：列表一次显示每个号的剩余积分与生图次数，区分**永久积分**（credit）与**临时积分**（bonusCredit，即将过期的单独标注）。
- **签到+领奖**：签到时自动把当前可领取的一次性积分任务（如生图任务 +5）一起领取。
- **手机 ↔ 电脑账户互导**：两端统一用 `dzmm-bridge-accounts v1` 格式导出/导入（公共字段 `label` + `cookie`），导出的 JSON 可直接另一端导入。
- **可设置端口**：界面/API 修改监听端口。

## 从源码构建

### Windows
```powershell
pip install pyinstaller
cd windows
pyinstaller dzmm_bridge.spec --noconfirm
# 产物：windows/dist/dzmm-bridge.exe
```

### Android
```bash
cd android
./gradlew assembleDebug --no-daemon
# 产物：android/app/build/outputs/apk/debug/app-debug.apk
```
需要 JDK 17 + Android SDK platform 35。

## 配置

复制 `windows/config.example.json` 为 `config.json`，填入你的 cookie：

```json
{
  "listen": {"host": "127.0.0.1", "port": 8787},
  "upstream": {"base": "https://www.dzmm.ai"},
  "active": "我的号1",
  "accounts": [
    {"label": "我的号1", "cookie": "base64-<你的 sb-rls-auth-token>", "enabled": true}
  ]
}
```

`config.json` 含凭据，已在 `.gitignore` 中排除，**永远不要提交**。

## License

MIT（代码）；dzmm.ai 相关服务归其各自所有者所有。
