"""家超智能灯（JiaChao）Home Assistant 集成。

账号密码登录家超云 → 发现设备 → MQTT(TLS) 连接 → 控制开关/亮度/颜色。
"""
from __future__ import annotations

import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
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
        await entry.async_start_reauth(hass)
        return False
    except JiaChaoAuthError as err:
        _LOGGER.error("jiachao 账号认证失败，需要重新认证: %s", err)
        await entry.async_start_reauth(hass)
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
        _LOGGER.error(
            "jiachao 已刷新 MQTT 凭据但仍被拒绝（%s），可能为云端限制或账号在 App 端占用",
            coordinator.mqtt.last_connect_reason,
        )
        return False
    _LOGGER.info("jiachao MQTT 凭据已刷新并重连成功（触发场景：%s）", trigger)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """设置集成入口：建 API、取设备详情、连 MQTT。"""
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

    # MQTT 连接放执行器线程（阻塞握手）
    await hass.async_add_executor_job(coordinator.connect_mqtt)

    # 启动即被拒（口令过期）→ 回云端换新口令重连
    if coordinator.mqtt.credentials_rejected:
        await _async_refresh_mqtt_credentials(
            hass, entry, api, coordinator, trigger="setup",
        )

    # 运行期重连被拒时同样刷新（回调在 paho 线程，切回事件循环线程执行）
    def _on_auth_failure() -> None:
        hass.loop.call_soon_threadsafe(
            hass.async_create_task,
            _async_refresh_mqtt_credentials(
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
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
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
