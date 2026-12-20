"""家超集成：数据协调器（持有 API + MQTT + 设备信息）。"""
from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant

from .api import JiaChaoAPI
from .mqtt_client import JiaChaoMQTT
from .const import (
    MQTT_USERNAME_ZONE,
    MQTT_DEFAULT_PORT,
    MQTT_DEFAULT_SNI,
)

_LOGGER = logging.getLogger(__name__)


class JiaChaoCoordinator:
    """协调 API 与 MQTT，向 light 实体提供状态。"""

    def __init__(self, hass: HomeAssistant, api: JiaChaoAPI,
                 device: dict, device_info: dict, options: dict):
        self.hass = hass
        self.api = api
        self.device = device
        self.device_info = device_info
        self.options = options
        self.device_id = str(device.get("ID", ""))
        # 注意用 or 链：alias 键存在但为空串时 .get 的默认值不生效
        self.device_alias = str(device.get("alias") or device.get("name") or "家超智能灯")
        self.device_model = str(device.get("model", device.get("mpid", "")))
        self._state_listener = None
        # 上次刷新 MQTT 凭据的时间（monotonic），用于节流
        self.last_credential_refresh = 0.0
        # 换新口令后仍被拒（疑似被手机 App 顶下线）
        self.refresh_was_kicked = False
        self._connection_listener = None
        # 后台自愈任务句柄（卸载时取消）
        self.self_heal_task = None

        # MQTT 参数：必须优先用 deviceInfo 实时返回的凭据。
        # 配置时存下的 _device["mqtt"] 口令是登录会话下发的、会过期；
        # 若优先用旧的，broker 会一直以「用户名密码错误/未授权」拒连。
        mqtt_cfg = (device_info.get("mqtt") if isinstance(device_info, dict) else None) \
            or device.get("mqtt") or {}
        # host 优先用域名（SNI），避免 IP 直连证书校验失败（真实证书只对域名有效）
        host = mqtt_cfg.get("domain") or MQTT_DEFAULT_SNI
        port = int(mqtt_cfg.get("port") or MQTT_DEFAULT_PORT)
        sni = mqtt_cfg.get("domain") or MQTT_DEFAULT_SNI
        mqtt_token = mqtt_cfg.get("token") or ""
        user_id = options.get("user_id", "")
        username = f"{self.device_id}_{MQTT_USERNAME_ZONE}{user_id}"

        # dc 编号（topic 中 smart/<deviceId>/dc/<dc>/...）：灯=25（与 product_id 一致）
        dc = str(device.get("dc") or device.get("product_id") or device.get("mpid") or "25")
        self.mqtt = JiaChaoMQTT(
            device_id=self.device_id,
            device_id_int=int(device.get("devIdInt", 0)),
            username=username,
            password=mqtt_token,
            host=host,
            port=port,
            sni=sni,
            home_id=int(device.get("homeID", 0)),
            room_id=int(device.get("roomID", 0)),
            dc=dc,
        )

    def set_state_listener(self, cb):
        self._state_listener = cb
        self.mqtt.set_state_callback(cb)

    def set_connection_listener(self, cb):
        """注册连接状态监听（MQTT 断线/恢复时通知实体刷新可用性）。"""
        self._connection_listener = cb
        self.mqtt.set_connection_callback(cb)

    def is_mqtt_connected(self) -> bool:
        """当前 MQTT 是否已连接。"""
        return bool(self.mqtt.client and self.mqtt.client.is_connected())

    def connect_mqtt(self) -> None:
        """连接 MQTT（阻塞调用，放执行器线程）。"""
        try:
            self.mqtt.connect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("jiachao mqtt connect failed: %s", err)
