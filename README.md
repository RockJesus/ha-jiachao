# 家超智能灯 · JiaChao Smart Light

把「家超」智能灯接入 Home Assistant：账号密码登录家超云 → 自动发现设备 → MQTT(TLS) 直连控制**开关 / 亮度 / 色温**。

<div align="center">

[![HACS 官方默认仓库](https://img.shields.io/badge/HACS-官方默认仓库已收录-41BDF5.svg)](https://github.com/hacs/default/pull/12368)
[![最新版本](https://img.shields.io/github/v/release/RockJesus/ha-jiachao)](https://github.com/RockJesus/ha-jiachao/releases/latest)
[![GitHub 下载量](https://img.shields.io/github/downloads/RockJesus/ha-jiachao/total)](https://github.com/RockJesus/ha-jiachao/releases)
[![HA 版本](https://img.shields.io/badge/Home%20Assistant-2024.1%2B-blue.svg)](https://www.home-assistant.io/)
[![许可证](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[![在 HACS 中打开](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=RockJesus&repository=ha-jiachao&category=integration)

</div>

> **English** — Custom Home Assistant integration for the JiaChao (家超) smart light (Winnermicro W800, dual-color-temperature, dtype=`LT` / product_id=`25`). Login with your own JiaChao account, devices are discovered automatically, and control goes over MQTT/TLS (on/off, brightness 0-255, color temp 2700-6500K). Unofficial, reverse-engineered from the mobile app. Every user gets an isolated random device UUID — no shared credentials. Requires Home Assistant 2024.1+. Install via HACS (search `jiachao`) or copy `custom_components/jiachao/` into `/config/custom_components/`. This is a personal research project, not affiliated with JiaChao or Winnermicro; use at your own risk.

---

## 📦 安装

**方式一：HACS（推荐）** — 已收录于 HACS 官方默认仓库。点上方按钮，或手动：HACS → 集成 → 搜索「家超智能灯」或 `jiachao` → 下载 → 重启 Home Assistant。

**方式二：手动** — 从 [Releases](https://github.com/RockJesus/ha-jiachao/releases) 下载最新版，把 `custom_components/jiachao/` 复制到 `/config/custom_components/`，重启。

> [!IMPORTANT]
> 需要 **Home Assistant 2024.1 及以上**（HAOS / Supervised / Container / Core 均可，2026.9 实测可用）。

## 🚀 配置

1. 设置 → 设备与服务 → 添加集成 → 搜索「**家超智能灯**」
2. 输入家超 App **手机号 + 密码**（设备 UUID 留空即可）
3. 若提示短信验证，输入自己手机收到的验证码
4. 选择要接入的灯设备 → 完成

> 高级：填入从自己家超 App 抓包得到的设备 UUID（如 `GET /v2/user/login` 请求参数），密码登录可**直接免短信验证码**。

## ✨ 功能

- **登录**：手机号 + 密码（MD5 摘要传输，明文不外泄）
- **独立 UUID**：每用户自动生成并持久化随机 UUID，**不共享、不内置任何固定 UUID**，服务器按「账号 + UUID」绑定信任，多用户互不干扰
- **短信二次验证**：首次在新设备登录需验证码（发到该用户自己的手机），之后密码登录免验证码
- **设备发现**：列出账号下全部家超设备并标注支持状态，待支持型号会明确提示
- **灯控**：开关 / 亮度（0-255）/ 色温（2700K 暖 → 6500K 冷线性渐变），亮度与色温互不影响
- **MQTT(TLS) 直连**：真实 topic `smart/<deviceId>/dc/<dc>/din|dout/...`，低延迟控制 + 状态订阅
- **离线可见**（v2.3.1+）：设备断连时点灯会**明确报错**而不是静默失败；断连超 30 秒实体标记为不可用，重连自动恢复

## 🔌 支持的实体

| 类型 | 实体 | 说明 |
|---|---|---|
| light | 家超智能灯（每设备一个） | 开关 / 亮度（0-255）/ 色温（2700-6500K 线性映射），MQTT 状态订阅低延迟刷新 |

## 🎯 设备支持范围

**当前仅支持双色温灯**（dtype=`LT` / product_id=`25`，W800 芯片）。

账号下的其他型号（RGB 彩灯、灯带、吸顶灯、开关、窗帘、安防等）会显示为「待支持」——它们的 MQTT 协议尚未抓包，没有真实流量数据无法安全实现。如需扩展，请抓取该型号的流量（模拟器 + Reqable，流程同本灯）后提 Issue / PR。

## 🛠 调试服务

排查时可以用 `jiachao.publish_raw` 按原文向设备下发一条命令，并拿到设备在等待时间内回传的原始消息：

```yaml
service: jiachao.publish_raw
data:
  payload: '{"m":{"req":{"a":"value_set","mo":225,"rand":123456}}}'
  wait: 3
```

回传的 `received` 里含每条消息的 topic 与 payload，主要用于确认协议行为。日常使用不需要调用。

若日志里持续出现「MQTT 认证被拒 / 未授权」，可以用 `jiachao.mqtt_probe` 做一次连接探测。它会用当前云端凭据分别按不同协议版本、不同客户端 ID、空口令等方式连一次家超 MQTT 服务器，只拿握手结果就断开，不发送任何控制命令：

```yaml
service: jiachao.mqtt_probe
```

返回内容包含设备号、用户名、服务器地址端口、凭据长度与前缀（口令本身做掩码），以及每种参数组合的握手结果，便于定位是「口令不被接受」还是「账号/设备侧限制」。结果可直接贴进 Issue。

## ❓ 常见问题

| 问题 | 说明 |
|---|---|
| 其他网友能登录自己的账号吗？ | **能**。每人留空 UUID 时集成自动生成**独立随机 UUID** 存入各自 HA 配置，服务器按「账号 + UUID」绑定信任，互不干扰 |
| 首次登录要验证码吗？ | 要（发到该用户自己的手机）。验证通过后 UUID 绑定该账号，**之后密码登录免验证码** |
| 我的账号会被他人影响吗？ | 不会。每人用自己的 UUID + 自己的账号；集成内不保存他人任何凭据 |
| 收不到验证码？ | 家超服务器限频（code=471），连续失败请间隔几分钟再试；也可填自己的 App UUID 绕过 |
| 登录被风控？ | 家超服务器可能对登录做风控，请勿高频重试 |
| 灯的状态色温映射？ | mo=225/129 为开、224 为关（实机确认）；wv=0 → 2700K（暖）、wv=1000 → 6500K（冷）线性映射 |
| HA 通知面板弹出「家超灯：会话被占，正在自动重试」？ | 说明家超云端在换新口令后仍拒绝 HA 的 MQTT 连接，最常见原因是**手机 App 与 HA 抢同一台设备的云端会话**。把手机 App 从后台彻底划掉（或退出登录），集成会在 5 分钟内自动重连，无需重新配置；同一问题 30 分钟内只提示一次，不会反复弹「重新配置」 |
| 点开关没反应、日志提示 MQTT 认证被拒？ | 云端下发的 MQTT 口令会随会话失效。集成会先只用当前登录态向云端换新口令重连（不触发短信验证、也不顶掉 App 会话），并每 5 分钟后台自动重试；只有登录态本身失效时才需要重新配置 |
| 重新认证成功后又被要求重新配置？ | 已从机制上消除：登录态失效才提示，且提示有 30 分钟节流；认证成功后 setup 即使再次连不上也只是通知面板提示 + 后台自动重连，不会再立刻弹「重新配置」 |
| 怎么报 bug？ | 集成页面 → 三点菜单 → **下载诊断信息**，内容已自动脱敏（token / 密码 / UUID / 设备号），可直接贴到 Issue |

## 📡 协议实现依据

2026-09-24 抓包实测锁定 + 用户实机确认：

| 层 | 结论 | 来源 |
| --- | --- | --- |
| API 域 | `https://dc02.iotdreamcatcher.net.cn:12443`（/v2/） | mitmproxy 抓包（明文） |
| 登录 | `GET /v2/user/login`，`password=MD5(密码)`；479 需短信验证；464 密码错误 | 实测 |
| 验证码 | `GET /v2/user/login/code`（发码，471 限频）；`GET /v2/user/code/login?code=<码>` | 实测 |
| MQTT | TLS 8883，SNI 域名；username=`<deviceId>_CN<userId>`，password=设备级 token；clientId=`and_<deviceId>_<随机>` | 手写 CONNECT 实测 CONNACK=0 |
| 命令 topic | `smart/<deviceId>/dc/25/din/config` | 订阅 `+/+/#` 抓到 App 流量 |
| 状态 topic | `smart/<deviceId>/dc/25/dout/status`、`/dout/online` | 同上（含设备 IP/MAC 上报） |
| 命令格式 | `{"m":{"req":{"a":"value_set","mo":...,"rand":...}}}` | 实测控制成功 |
| 开关 | `value_set mo=225`（开）/ `mo=224`（关） | 实机确认 |
| 亮度 | `value_set mo=129 lc=<0-255> wv=<当前色温> wh=500` | 实测 lc=60/116/230 生效 |
| 色温 | `value_set mo=129 lc=<当前亮度> wv=<0-1000: 0暖→1000冷> wh=500` | 实机确认，亮度保持不变 |

## ⚠️ 免责声明

1. **非官方项目**：个人逆向研究作品，与「家超」、Winnermicro 及任何官方主体**无任何关联、未经授权**；相关商标归各自权利人所有。
2. **仅供学习研究**：包含逆向所得协议素材（API 端点、MQTT topic、命令载荷），仅限个人学习与自用，请勿商用。
3. **风险自担**：使用本集成可能导致账号风控、功能失效或违反服务条款，**一切风险与责任由使用者自行承担**。
4. **数据本地**：账号与设备数据仅存储在你自己的 Home Assistant 中，除家超官方服务端外不向任何第三方传输。
5. **下架配合**：若相关权利方要求移除，作者将配合下架。

## 💖 支持作者

[![RJ](https://img.shields.io/badge/Rock-Jesus-purple.svg)](https://rockjesus.cn)
