"""家超智能灯（JiaChao）Home Assistant 集成。

账号密码登录家超云 → 发现设备 → MQTT(TLS) 连接 → 控制开关/亮度/颜色。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time

import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.core import ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import JiaChaoAPI, JiaChaoAuthError, JiaChaoCodeRequiredError
from .const import (
    DOMAIN, MQTT_DEFAULT_PORT, MQTT_DEFAULT_SNI,
    MQTT_USERNAME_ZONE, PLATFORMS,
)
from .coordinator import JiaChaoCoordinator

_LOGGER = logging.getLogger(__name__)

# 凭据刷新节流（秒）：避免云端风控下反复登录
REFRESH_MIN_INTERVAL = 300

# 「重新配置」提示节流（秒）：MQTT 持续被拒时不要每次都弹横幅。
# 否则用户刚在集成里认证成功、setup 又把 issue 建回来，观感就是「一直让人重新配置」。
REAUTH_PROMPT_MIN_INTERVAL = 1800

# 后台自愈间隔（秒）：只用现有 token 重取 deviceInfo 后重连，不发登录请求、不触发短信风控
SELF_HEAL_INTERVAL = 300

# 调试服务：按原文向设备下发命令并回显期间收到的状态消息，用于试探协议
SERVICE_PUBLISH_RAW = "publish_raw"

# 诊断服务：一次性探测 broker 对多种连接参数的接受情况（凭据做掩码，不落明文）
SERVICE_MQTT_PROBE = "mqtt_probe"
SERVICE_MQTT_PROBE_SCHEMA = vol.Schema({})
SERVICE_PUBLISH_RAW_SCHEMA = vol.Schema({
    vol.Required("payload"): cv.string,
    vol.Optional("wait", default=3): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
    vol.Optional("entry_id"): cv.string,
})

# 持久通知 id（固定值，保证同一问题只留一条，重复触发只更新内容）
NOTIFY_ID = "jiachao_mqtt_auth"


def _device_alias_from_info(device_info: dict) -> str:
    """从 deviceInfo 里取设备别名（兼容 device 子对象 / 扁平两种结构）。"""
    if not isinstance(device_info, dict):
        return ""
    for source in (device_info.get("device"), device_info):
        if not isinstance(source, dict):
            continue
        for key in ("alias", "name", "nickName", "nickname", "roomName"):
            value = str(source.get(key) or "").strip()
            if value:
                return value
    return ""


def _alias_from_entry_title(entry: ConfigEntry) -> str:
    """从「家超 睡眠灯」这类标题里剥出设备别名。"""
    title = str(entry.title or "").strip()
    for prefix in ("家超 ", "家超"):
        if title.startswith(prefix):
            return title[len(prefix):].strip()
    return title


async def _async_start_reauth(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """触发「重新认证」流程（兼容同步/协程两种签名）。

    ``ConfigEntry.async_start_reauth`` 在新版 HA 里是 ``@callback``（同步、返回 None），
    旧版是协程。直接 ``await`` 会在新版抛
    ``TypeError: 'NoneType' object can't be awaited``，把整个 setup 打挂
    （v2.3.4 在 HA 2026.12 实测：本该弹重新认证，结果变成 setup 失败）。
    """
    result = entry.async_start_reauth(hass)
    if inspect.isawaitable(result):
        await result


def _notify_auth_issue(hass: HomeAssistant, kicked: bool, reason: str) -> None:
    """MQTT 凭据被拒且自动恢复失败时，在 HA 通知面板留一条可点开看的提示。"""
    if kicked:
        message = (
            f"家超云端在换新口令后仍拒绝 HA 的 MQTT 连接（{reason}）。\n\n"
            "最常见原因：家超手机 App 正在使用同一台设备的云端会话，"
            "两端抢同一条 MQTT 凭据，HA 被顶掉。\n\n"
            "处理：把手机 App 从后台彻底划掉（或退出登录），集成会在 5 分钟内自动重连；"
            "也可点「重新配置」重新登录一次。为避免反复弹窗打扰，"
            "同一个问题 30 分钟内只会提示一次。"
        )
        title = "家超灯：MQTT 会话被占，正在自动重试"
    else:
        message = (
            f"家超灯无法建立 MQTT 连接，自动换新口令也没成功（{reason}）。\n\n"
            "集成会在后台每 5 分钟自动重试；若长时间不恢复，"
            "点「重新配置」重新登录（云端偶尔要求短信验证码）。"
        )
        title = "家超灯：暂时连不上云端，正在自动重试"
    persistent_notification.async_create(
        hass, message, title=title, notification_id=NOTIFY_ID,
    )


def _dismiss_auth_notification(hass: HomeAssistant) -> None:
    """连接恢复后撤掉旧的告警通知。"""
    persistent_notification.async_dismiss(hass, NOTIFY_ID)


def _reauth_prompt_allowed(entry: ConfigEntry) -> bool:
    """距离上次弹「重新配置」是否已过节流窗口。"""
    try:
        last = float(entry.data.get("_reauth_prompt_at") or 0)
    except (TypeError, ValueError):
        last = 0.0
    return time.time() - last >= REAUTH_PROMPT_MIN_INTERVAL


def _mark_reauth_prompt(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """记录本次弹窗时间，用于节流。"""
    data = dict(entry.data)
    data["_reauth_prompt_at"] = time.time()
    hass.config_entries.async_update_entry(entry, data=data)


async def _async_maybe_start_reauth(hass: HomeAssistant, entry: ConfigEntry,
                                    reason: str) -> None:
    """按节流窗口弹「重新配置」，避免认证成功后立刻又被弹一次。"""
    if not _reauth_prompt_allowed(entry):
        _LOGGER.warning(
            "jiachao 最近已提示过重新配置，本次不再重复弹窗（%s）", reason,
        )
        return
    _mark_reauth_prompt(hass, entry)
    await _async_start_reauth(hass, entry)


async def _async_apply_device_info_credentials(
    hass: HomeAssistant, entry: ConfigEntry, api: JiaChaoAPI, coordinator,
) -> bool | None:
    """用当前 token 重取 deviceInfo 拿到实时 MQTT 口令并重连（不登录）。

    这条路径不碰账号密码登录：登录在云端会要求短信二次验证（风控），
    还会把手机 App 的会话顶掉，正是「越修越乱」的来源。

    返回 True=已重连成功；False=取不到口令或仍被拒；None=token 本身失效需走登录。
    """
    device_id = str(entry.data.get("device_id") or "")
    try:
        device_info = await api.get_device_info(device_id)
    except JiaChaoAuthError as err:
        _LOGGER.debug("jiachao 当前 token 已失效，需要走登录: %s", err)
        return None
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("jiachao 重取 deviceInfo 失败（稍后自动重试）: %s", err)
        return False

    mqtt_cfg = (device_info.get("mqtt") or {}) if isinstance(device_info, dict) else {}
    mqtt_token = str(mqtt_cfg.get("token") or "")
    if not mqtt_token:
        _LOGGER.warning(
            "jiachao 云端 deviceInfo 未返回 MQTT 口令（该字段为空，长度 0），稍后重试",
        )
        return False

    user_id = str(entry.data.get("user_id") or "")
    username = f"{device_id}_{MQTT_USERNAME_ZONE}{user_id}"
    host = mqtt_cfg.get("domain") or MQTT_DEFAULT_SNI
    port = int(mqtt_cfg.get("port") or MQTT_DEFAULT_PORT)

    await hass.async_add_executor_job(
        coordinator.mqtt.update_credentials,
        username, mqtt_token, host, port, host,
    )
    await hass.async_add_executor_job(coordinator.connect_mqtt)

    if coordinator.mqtt.is_connected:
        data = dict(entry.data)
        data.update({
            "mqtt_token": mqtt_token,
            "mqtt_username": username,
            "mqtt_host": host,
            "mqtt_port": port,
        })
        hass.config_entries.async_update_entry(entry, data=data)
        _LOGGER.info("jiachao 已用云端实时 MQTT 口令重连成功")
        return True

    coordinator.refresh_was_kicked = True
    _LOGGER.error(
        "jiachao 用云端实时 MQTT 口令仍被拒（%s）",
        coordinator.mqtt.last_connect_reason or "连接超时",
    )
    return False


async def _async_refresh_mqtt_credentials(
    hass: HomeAssistant, entry: ConfigEntry, api: JiaChaoAPI,
    coordinator, trigger: str = "startup",
) -> bool:
    """MQTT 凭据被拒时自动恢复（返回是否重连成功）。

    分两级，先便宜后昂贵：
      1. 有 token 就先只用 token 取 deviceInfo 换实时 MQTT 口令（不发登录请求）；
      2. 只有 deviceInfo 明确返回 token 失效时，才用账号密码登录；
         登录若要求短信验证码，按节流窗口提示「重新配置」。
    """
    now = time.monotonic()
    if now - getattr(coordinator, "last_credential_refresh", 0.0) < REFRESH_MIN_INTERVAL:
        _LOGGER.debug("jiachao 凭据刷新节流中（%s），跳过", trigger)
        return False
    coordinator.last_credential_refresh = now
    coordinator.refresh_was_kicked = False

    token = str(entry.data.get("token") or "")
    if token:
        result = await _async_apply_device_info_credentials(hass, entry, api, coordinator)
        if result:
            _LOGGER.info("jiachao MQTT 已恢复（触发场景：%s，只换口令未登录）", trigger)
            return True
        if result is False:
            # 口令是最新的却仍被拒：登录也救不回来，只会触发短信风控并顶掉 App 会话
            return False

    username = entry.data.get("username", "")
    password = entry.data.get("password", "")
    if not username or not password:
        _LOGGER.error("jiachao 缺少账号密码，无法刷新 MQTT 凭据，请重新配置集成")
        return False

    try:
        login = await api.login(
            username, password, uuid_val=entry.data.get("device_uuid") or None,
        )
    except JiaChaoCodeRequiredError as err:
        _LOGGER.error("jiachao token 失效且云端要求短信验证码: %s", err)
        await _async_maybe_start_reauth(hass, entry, "登录需短信验证码")
        return False
    except JiaChaoAuthError as err:
        _LOGGER.error("jiachao 账号认证失败，需要重新认证: %s", err)
        await _async_maybe_start_reauth(hass, entry, f"账号认证失败: {err}")
        return False
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("jiachao 刷新凭据时登录失败（稍后自动重试）: %s", err)
        return False

    new_token = login.get("token", "")
    if new_token:
        api._token = new_token  # noqa: SLF001 - 登录态交给同一个 API 实例
    data = dict(entry.data)
    data["token"] = new_token
    data["user_id"] = str(login.get("userId") or entry.data.get("user_id") or "")
    hass.config_entries.async_update_entry(entry, data=data)

    ok = await _async_apply_device_info_credentials(hass, entry, api, coordinator)
    if ok:
        _LOGGER.info("jiachao MQTT 凭据已刷新并重连成功（触发场景：%s）", trigger)
        return True
    return False


async def _async_recover_mqtt(
    hass: HomeAssistant, entry: ConfigEntry, api: JiaChaoAPI,
    coordinator, trigger: str,
) -> bool:
    """认证被拒时尝试自动恢复；成功撤通知，失败在通知面板留下可操作提示。"""
    ok = await _async_refresh_mqtt_credentials(hass, entry, api, coordinator, trigger)
    if ok or coordinator.mqtt.is_connected:
        _dismiss_auth_notification(hass)
        return True
    _notify_auth_issue(
        hass,
        kicked=bool(getattr(coordinator, "refresh_was_kicked", False)),
        reason=coordinator.mqtt.last_connect_reason or "连接超时",
    )
    return False


async def _async_self_heal_loop(
    hass: HomeAssistant, entry: ConfigEntry, api: JiaChaoAPI, coordinator,
) -> None:
    """后台自愈：断开时每 SELF_HEAL_INTERVAL 秒用现有 token 换口令重连一次。"""
    while True:
        await asyncio.sleep(SELF_HEAL_INTERVAL)
        if coordinator.mqtt.is_connected:
            continue
        try:
            if await _async_apply_device_info_credentials(hass, entry, api, coordinator):
                _LOGGER.info("jiachao 后台自愈重连成功")
                _dismiss_auth_notification(hass)
                coordinator.last_credential_refresh = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("jiachao 后台自愈失败（下轮再试）: %s", err)


def _pick_coordinator(hass: HomeAssistant, entry_id: str | None):
    entries = hass.data.get(DOMAIN, {})
    if entry_id:
        return entries.get(entry_id)
    for key, value in entries.items():
        if not key.startswith("_") and hasattr(value, "mqtt"):
            return value
    return None


async def _async_handle_publish_raw(call: ServiceCall) -> ServiceResponse:
    """按原文下发一条命令，返回等待期间设备回传的原始消息。"""
    coordinator = _pick_coordinator(call.hass, call.data.get("entry_id"))
    if coordinator is None:
        raise HomeAssistantError("家超集成未就绪（找不到已加载的配置项）")

    since = time.monotonic()
    await call.hass.async_add_executor_job(
        coordinator.mqtt.publish_raw, call.data["payload"]
    )
    wait = call.data.get("wait", 3)
    if wait:
        await asyncio.sleep(wait)
    messages = await call.hass.async_add_executor_job(
        coordinator.mqtt.recent_messages, since
    )
    return {
        "sent": call.data["payload"],
        "received": [
            {"topic": m["topic"], "payload": m["payload"]} for m in messages
        ],
    }


def _mask_secret(value: str) -> dict:
    """掩码展示凭据：只暴露长度与首尾几字符，避免明文口令进日志/响应。"""
    text = str(value or "")
    if not text:
        return {"len": 0, "head": "", "tail": ""}
    return {
        "len": len(text),
        "head": text[:4],
        "tail": text[-2:] if len(text) > 8 else "",
    }


def _probe_one(username: str, password: str, host: str, port: int,
               protocol: int, client_id: str, use_tls: bool,
               timeout: float = 8.0) -> dict:
    """单次连接探测：只建连拿 CONNACK，不发命令，立即断开。"""
    import ssl as _ssl  # noqa: PLC0415

    import paho.mqtt.client as mqtt  # noqa: PLC0415

    result = {"rc": None, "reason": "", "error": ""}
    try:
        # paho-mqtt 2.x 必须传 callback_api_version；1.x 不支持该参数 → 兼容写法
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id, protocol=protocol,
        )
    except (AttributeError, TypeError):
        client = mqtt.Client(client_id=client_id, protocol=protocol)
    if use_tls:
        client.tls_set_context(_ssl.create_default_context())
    if username or password:
        client.username_pw_set(username, password)

    done = {"hit": False}

    def _rc_detail(rc) -> tuple:
        value = getattr(rc, "value", None)  # paho 2.x ReasonCode
        if isinstance(value, int):
            return value, str(rc)
        if isinstance(rc, int):
            try:
                return rc, mqtt.connack_string(rc)
            except Exception:  # noqa: BLE001
                return rc, str(rc)
        return None, str(rc)

    def _on_connect(cl, userdata, flags, rc, *args):
        done["hit"] = True
        code, text = _rc_detail(rc)
        result["rc"] = code
        result["reason"] = text
        cl.disconnect()

    client.on_connect = _on_connect
    try:
        client.connect(host, port, keepalive=20)
        client.loop_start()
        waited = 0.0
        while not done["hit"] and waited < timeout:
            time.sleep(0.1)
            waited += 0.1
        client.loop_stop()
        if not done["hit"]:
            result["error"] = f"{timeout}s 内无 CONNACK"
    except Exception as err:  # noqa: BLE001
        result["error"] = f"{type(err).__name__}: {err}"
    finally:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass
    return result


def _run_mqtt_probe(entry_data: dict) -> dict:
    """对当前凭据跑一组连接变体，定位 broker 到底在拒什么。"""
    import random  # noqa: PLC0415

    import paho.mqtt.client as mqtt  # noqa: PLC0415

    device_id = str(entry_data.get("device_id") or "")
    user_id = str(entry_data.get("user_id") or "")
    mqtt_token = str(entry_data.get("mqtt_token") or "")
    stored_user = str(entry_data.get("mqtt_username") or "")
    host = str(entry_data.get("mqtt_host") or MQTT_DEFAULT_SNI)
    port = int(entry_data.get("mqtt_port") or MQTT_DEFAULT_PORT)
    username = stored_user or f"{device_id}_{MQTT_USERNAME_ZONE}{user_id}"

    variants = [
        ("当前参数（TLS 8883 · MQTT3.1.1 · clientId=and_<id>_<rand>）", {
            "username": username, "password": mqtt_token, "host": host,
            "port": port, "protocol": mqtt.MQTTv311,
            "client_id": f"and_{device_id}_{random.randint(100000, 999999)}",
            "use_tls": True,
        }),
        ("clientId 用裸设备号", {
            "username": username, "password": mqtt_token, "host": host,
            "port": port, "protocol": mqtt.MQTTv311,
            "client_id": device_id, "use_tls": True,
        }),
        ("MQTT 3.1 协议", {
            "username": username, "password": mqtt_token, "host": host,
            "port": port, "protocol": mqtt.MQTTv31,
            "client_id": f"and_{device_id}_{random.randint(100000, 999999)}",
            "use_tls": True,
        }),
        ("MQTT 5 协议", {
            "username": username, "password": mqtt_token, "host": host,
            "port": port, "protocol": mqtt.MQTTv5,
            "client_id": f"and_{device_id}_{random.randint(100000, 999999)}",
            "use_tls": True,
        }),
        ("空口令（验证是否口令本身不被接受）", {
            "username": username, "password": "", "host": host,
            "port": port, "protocol": mqtt.MQTTv311,
            "client_id": f"and_{device_id}_{random.randint(100000, 999999)}",
            "use_tls": True,
        }),
        ("明文 1883 端口", {
            "username": username, "password": mqtt_token, "host": host,
            "port": 1883, "protocol": mqtt.MQTTv311,
            "client_id": f"and_{device_id}_{random.randint(100000, 999999)}",
            "use_tls": False,
        }),
    ]

    results = []
    for label, kwargs in variants:
        outcome = _probe_one(**kwargs)
        results.append({"variant": label, **outcome})

    return {
        "device_id": device_id,
        "user_id_len": len(user_id),
        "username": username,
        "mqtt_host": host,
        "mqtt_port": port,
        "mqtt_token": _mask_secret(mqtt_token),
        "login_token": _mask_secret(str(entry_data.get("token") or "")),
        "has_device_uuid": bool(entry_data.get("device_uuid")),
        "reauth_prompt_at": entry_data.get("_reauth_prompt_at"),
        "results": results,
    }


async def _async_handle_mqtt_probe(call: ServiceCall) -> ServiceResponse:
    """诊断服务：探测 broker 对各连接变体的接受情况（凭据掩码）。"""
    entries = call.hass.config_entries.async_entries(DOMAIN)
    if not entries:
        raise HomeAssistantError("家超集成未配置")
    entry = entries[0]

    # 先探云端 HTTP：当前登录态还能不能取到 deviceInfo、还发不发 mqtt 口令
    cloud: dict = {}
    api = JiaChaoAPI(async_get_clientsession(call.hass))
    token = str(entry.data.get("token") or "")
    if token:
        api._token = token  # noqa: SLF001 - 只读探测
    try:
        info = await api.get_device_info(str(entry.data.get("device_id") or ""))
        mqtt_cfg = (info.get("mqtt") or {}) if isinstance(info, dict) else {}
        cloud = {
            "ok": True,
            "device_info_keys": sorted(info.keys()) if isinstance(info, dict) else [],
            "mqtt_domain": mqtt_cfg.get("domain"),
            "mqtt_port": mqtt_cfg.get("port"),
            "mqtt_token": _mask_secret(str(mqtt_cfg.get("token") or "")),
        }
    except Exception as err:  # noqa: BLE001
        cloud = {"ok": False, "error": f"{type(err).__name__}: {err}"}

    result = await call.hass.async_add_executor_job(_run_mqtt_probe, dict(entry.data))
    result["cloud_device_info"] = cloud
    return result


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """设置集成入口：建 API、取设备详情、连 MQTT。"""
    # setup 重试/重载时先清掉上一轮的残留连接。上一轮若半途抛异常退出，
    # 它创建的 paho 客户端不会被回收，会拿着过期口令每 60 秒重连一次、
    # 持续刷「认证被拒」（v2.3.4 实测刷了 850+ 条 / 14 小时）。
    stale = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if stale is not None:
        try:
            await hass.async_add_executor_job(stale.mqtt.disconnect)
            _LOGGER.debug("jiachao 已断开上一轮残留的 MQTT 连接")
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("jiachao 清理残留 MQTT 连接失败: %s", err)
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)

    api = JiaChaoAPI(async_get_clientsession(hass))
    token = entry.data.get("token", "")
    user_id = entry.data.get("user_id", "")
    if token:
        api._token = token  # 使用配置保存的登录 token
    else:
        # 无 token 时用账号密码重新登录（沿用配置里持久化的用户独立 uuid，减少二次验证）
        try:
            device_uuid = entry.data.get("device_uuid", "")
            login_result = await api.login(
                entry.data["username"], entry.data["password"],
                uuid_val=device_uuid or None,
            )
            token = login_result.get("token", "")
            user_id = login_result.get("userId", user_id)
        except JiaChaoAuthError as err:
            # 认证失败（密码错误/token 过期）→ 触发 reauth，而非永久标红
            raise ConfigEntryAuthFailed(f"jiachao 登录认证失败: {err}") from err
        except Exception as err:  # noqa: BLE001
            # 网络/服务端临时故障 → 稍后自动重试
            _LOGGER.warning(
                "jiachao 重新登录暂时失败（若提示需要短信验证码，请在集成配置里重新输入账号密码"
                "或填入自己的设备 UUID）: %s", err)
            raise ConfigEntryNotReady(f"jiachao 登录失败，等待重试: {err}") from err

    # 设备信息（含 mqtt 凭据）
    try:
        device_info = await api.get_device_info(entry.data.get("device_id", ""))
    except JiaChaoAuthError as err:
        # token 失效/认证失败 → 触发 reauth，不能静默吞掉（否则实体不可控且不弹认证）
        raise ConfigEntryAuthFailed(f"jiachao token 已失效，需要重新认证: {err}") from err
    except Exception as err:  # noqa: BLE001
        # 网络/服务端临时故障：保留 last-known 设备信息继续 setup，MQTT 凭据取不到则后台重试
        _LOGGER.warning("jiachao deviceInfo failed: %s", err)
        device_info = {}

    # 设备对象：优先从配置保存的列表里取，其次 deviceInfo
    device = entry.data.get("_device") or {}
    if not device and device_info:
        device = device_info.get("device", device_info)

    # 云端设备列表的 alias 可能被清空（别名/房间由云端另一侧维护）。
    # 依次用 deviceInfo、entry 标题兜底，并把结果写回，避免设备名退化成空。
    device = dict(device)
    if not str(device.get("alias") or "").strip():
        resolved = _device_alias_from_info(device_info) or _alias_from_entry_title(entry)
        if resolved:
            device["alias"] = resolved
            data = dict(entry.data)
            data["_device"] = device
            hass.config_entries.async_update_entry(entry, data=data)
            _LOGGER.debug("jiachao 设备别名为空，已补齐为「%s」", resolved)

    # MQTT 用户名由 deviceId_zone+userId 拼成，userId 为空会被 broker 直接拒连，必须补齐
    if not user_id and token:
        try:
            info = await api.get_user_info()
            user_id = str((info or {}).get("userId") or "")
            if user_id:
                data = dict(entry.data)
                data["user_id"] = user_id
                hass.config_entries.async_update_entry(entry, data=data)
                _LOGGER.info("jiachao 已补充 userId（MQTT 用户名所用）")
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("jiachao 获取 userId 失败: %s", err)

    options = {
        "user_id": str(user_id),
    }
    coordinator = JiaChaoCoordinator(hass, api, device, device_info, options)

    # setup 后半段任何异常都必须断开已建好的 MQTT 客户端再抛出，
    # 否则 paho 后台线程会一直重连，留下永不退出的「幽灵连接」。
    try:
        # MQTT 连接放执行器线程（阻塞握手）
        await hass.async_add_executor_job(coordinator.connect_mqtt)

        # 启动即被拒（口令过期）→ 回云端换新口令重连
        if coordinator.mqtt.credentials_rejected:
            await _async_recover_mqtt(hass, entry, api, coordinator, trigger="setup")
        elif coordinator.mqtt.is_connected:
            _dismiss_auth_notification(hass)

        # 运行期重连被拒时同样刷新（回调在 paho 线程，切回事件循环线程执行）
        def _on_auth_failure() -> None:
            hass.loop.call_soon_threadsafe(
                hass.async_create_task,
                _async_recover_mqtt(
                    hass, entry, api, coordinator, trigger="reconnect",
                ),
            )

        coordinator.mqtt.set_auth_failure_handler(_on_auth_failure)

        if not coordinator.mqtt.is_connected:
            _LOGGER.error(
                "jiachao MQTT 未连上（%s），开关暂不可用；实体与最后状态保留",
                coordinator.mqtt.last_connect_reason or "连接超时",
            )

        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
        if not hass.services.has_service(DOMAIN, SERVICE_PUBLISH_RAW):
            hass.services.async_register(
                DOMAIN, SERVICE_PUBLISH_RAW, _async_handle_publish_raw,
                schema=SERVICE_PUBLISH_RAW_SCHEMA,
                supports_response=SupportsResponse.OPTIONAL,
            )
        if not hass.services.has_service(DOMAIN, SERVICE_MQTT_PROBE):
            hass.services.async_register(
                DOMAIN, SERVICE_MQTT_PROBE, _async_handle_mqtt_probe,
                schema=SERVICE_MQTT_PROBE_SCHEMA,
                supports_response=SupportsResponse.ONLY,
            )

        # 后台自愈：断开时定时用现有 token 换口令重连，不打扰用户、不触发短信风控
        heal = _async_self_heal_loop(hass, entry, api, coordinator)
        create_bg = getattr(entry, "async_create_background_task", None)
        if callable(create_bg):
            coordinator.self_heal_task = create_bg(
                hass, heal, "jiachao_mqtt_self_heal",
            )
        else:  # 旧版 HA 兜底
            coordinator.self_heal_task = hass.async_create_task(heal)

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        await hass.async_add_executor_job(coordinator.mqtt.disconnect)
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """卸载：断开 MQTT、停掉后台自愈任务。"""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator:
        task = getattr(coordinator, "self_heal_task", None)
        if task is not None and not task.done():
            task.cancel()
        await hass.async_add_executor_job(coordinator.mqtt.disconnect)
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok
