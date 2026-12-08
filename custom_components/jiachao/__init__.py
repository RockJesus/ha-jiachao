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

# 调试服务：按原文向设备下发命令并回显期间收到的状态消息，用于试探协议
SERVICE_PUBLISH_RAW = "publish_raw"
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
            f"家超云端在换新口令后仍拒绝 HA 的 MQTT 凭据（{reason}）。\n\n"
            "最常见原因：**手机 App 重新登录过**，把 HA 的会话顶下线了。\n\n"
            "处理：设置 → 设备与服务 → 「家超 睡眠灯」→ 重新配置，输入账号密码即可恢复"
            "（同一账号，不需要改任何设备设置）。"
        )
        title = "家超灯：会话被顶下线，需要重新登录"
    else:
        message = (
            f"家超灯无法建立 MQTT 连接，自动刷新凭据也没成功（{reason}）。\n\n"
            "处理：设置 → 设备与服务 → 「家超 睡眠灯」→ 重新配置，输入账号密码"
            "（若提示需要短信验证码，填入自己 App 抓到的 UUID 可免验证）。"
        )
        title = "家超灯：需要重新登录"
    persistent_notification.async_create(
        hass, message, title=title, notification_id=NOTIFY_ID,
    )


def _dismiss_auth_notification(hass: HomeAssistant) -> None:
    """连接恢复后撤掉旧的告警通知。"""
    persistent_notification.async_dismiss(hass, NOTIFY_ID)


async def _async_refresh_mqtt_credentials(
    hass: HomeAssistant, entry: ConfigEntry, api: JiaChaoAPI,
    coordinator, trigger: str = "startup",
) -> bool:
    """MQTT 凭据被拒时，重新登录云端取新口令重连（返回是否重连成功）。

    家超云下发的 MQTT 口令随登录会话失效；只用本地旧口令重连会被 broker
    以「用户名密码错误 / 未授权」持续拒绝，必须回云端换新。
    """
    now = time.monotonic()
    if now - getattr(coordinator, "last_credential_refresh", 0.0) < REFRESH_MIN_INTERVAL:
        _LOGGER.debug("jiachao 凭据刷新节流中（%s），跳过", trigger)
        return False
    coordinator.last_credential_refresh = now
    coordinator.refresh_was_kicked = False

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
        _LOGGER.error("jiachao 刷新凭据需短信验证码，请重新配置集成: %s", err)
        await _async_start_reauth(hass, entry)
        return False
    except JiaChaoAuthError as err:
        _LOGGER.error("jiachao 账号认证失败，需要重新认证: %s", err)
        await _async_start_reauth(hass, entry)
        return False
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("jiachao 刷新凭据时登录失败（稍后自动重试）: %s", err)
        return False

    new_token = login.get("token", "")
    new_user_id = login.get("userId") or entry.data.get("user_id", "")

    try:
        device_info = await api.get_device_info(entry.data.get("device_id", ""))
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("jiachao 刷新凭据时取设备信息失败（稍后自动重试）: %s", err)
        return False

    mqtt_cfg = (device_info.get("mqtt") or {}) if isinstance(device_info, dict) else {}
    new_mqtt_token = mqtt_cfg.get("token") or ""
    if not new_mqtt_token:
        _LOGGER.warning("jiachao 云端未返回新的 MQTT 凭据，稍后自动重试")
        return False

    new_username = f"{entry.data.get('device_id', '')}_{MQTT_USERNAME_ZONE}{new_user_id}"
    host = mqtt_cfg.get("domain") or MQTT_DEFAULT_SNI
    port = int(mqtt_cfg.get("port") or MQTT_DEFAULT_PORT)

    await hass.async_add_executor_job(
        coordinator.mqtt.update_credentials,
        new_username, new_mqtt_token, host, port, host,
    )
    # 持久化新凭据：下次重启用有效口令，少一轮拒绝
    data = dict(entry.data)
    data.update({
        "token": new_token,
        "user_id": str(new_user_id),
        "mqtt_token": new_mqtt_token,
        "mqtt_username": new_username,
    })
    hass.config_entries.async_update_entry(entry, data=data)

    if coordinator.mqtt.credentials_rejected:
        coordinator.refresh_was_kicked = True
        _LOGGER.error(
            "jiachao 已刷新 MQTT 凭据但仍被拒绝（%s），可能为账号在 App 端重新登录顶掉会话",
            coordinator.mqtt.last_connect_reason,
        )
        return False
    _LOGGER.info("jiachao MQTT 凭据已刷新并重连成功（触发场景：%s）", trigger)
    return True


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
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        await hass.async_add_executor_job(coordinator.mqtt.disconnect)
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """卸载：断开 MQTT。"""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator:
        await hass.async_add_executor_job(coordinator.mqtt.disconnect)
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok
