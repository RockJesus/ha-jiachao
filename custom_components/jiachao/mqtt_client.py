"""家超 MQTT 客户端（TLS 直连家超云端 broker，真实协议实测版 2026-09-24）。

实测协议（2026-09-24 用真实凭据连 broker 验证）：
  - broker: dc02-lvs.iotdreamcatcher.net.cn:8883（TLS, SNI=域名）
  - 凭据: username=<deviceId>_<zone><userId>, password=设备级 mqtt token
  - clientId: and_<deviceId>_<随机后缀>
  - 命令 topic: smart/<deviceId>/dc/25/din/config
  - 状态 topic: smart/<deviceId>/dc/25/dout/#  (status/online/info)
  - payload: {"m":{"req":{...}}} 命令；{"m":{"res":{...}}} 状态
  - 开关: value_set mo=224(开)/225(关)；亮度/颜色: value_set mo=129 lc/wv/wh
"""
from __future__ import annotations

import collections
import json
import logging
import random
import ssl
import threading
import time

import paho.mqtt.client as mqtt

from .const import (
    MQTT_CLIENT_ID_PREFIX,
    MQTT_DEFAULT_HOST,
    MQTT_DEFAULT_PORT,
    MQTT_DEFAULT_SNI,
    light_topics,
    CMD_OPEN_MODE,
    CMD_CLOSE_MODE,
    CMD_NORMAL_MODE,
    CMD_WH_WHITE,
    BRIGHTNESS_MAX,
    WV_MAX,
    COLOR_TEMP_MIN_K,
    COLOR_TEMP_MAX_K,
    DEFAULT_WV,
)

_LOGGER = logging.getLogger(__name__)

# paho 2.x（CallbackAPIVersion.VERSION2）在 on_connect 里把 CONNACK 转成 MQTT v5 ReasonCode：
# rc.value 是 v5 码（Success=0 / Bad user name or password=134 / Not authorized=135），
# 不是 v3 的 0-5。若直接把 rc.value 交给 connack_string(int)，全部落进 "unknown reason"
# 分支，真实原因（凭据失效被拒）被掩盖。这里统一按名字判读。
_AUTH_FAILURE_REASONS = {
    "Bad user name or password",
    "Not authorized",
    "Client identifier not valid",
}
_AUTH_FAILURE_CODES = {2, 4, 5}  # paho 1.x int CONNACK：标识符被拒 / 用户名密码错 / 未授权


def _rc_name(rc) -> str:
    """on_connect 的 rc（int 或 paho 2.x ReasonCode）→ 可读文本。"""
    try:
        if isinstance(rc, int):
            return mqtt.connack_string(rc)
        return str(rc)
    except Exception:  # noqa: BLE001
        return str(rc)


def _rc_is_success(rc) -> bool:
    try:
        if isinstance(rc, int):
            return rc == 0
        return str(rc) == "Success"
    except Exception:  # noqa: BLE001
        return False


def _rc_is_auth_failure(rc) -> bool:
    """凭据类失败（口令过期/被拒），可尝试回云端刷新凭据后重连。"""
    try:
        if isinstance(rc, int):
            return rc in _AUTH_FAILURE_CODES
        return str(rc) in _AUTH_FAILURE_REASONS
    except Exception:  # noqa: BLE001
        return False



class JiaChaoNotConnected(Exception):
    """MQTT 未连接时下发命令（由 light 平台转换为 HomeAssistantError 提示用户）。"""


class JiaChaoMQTT:
    """管理一个设备的 MQTT 连接。"""

    def __init__(
        self,
        device_id: str,
        device_id_int: int,
        username: str,
        password: str,
        host: str = MQTT_DEFAULT_HOST,
        port: int = MQTT_DEFAULT_PORT,
        sni: str = MQTT_DEFAULT_SNI,
        home_id: int = 0,
        room_id: int = 0,
        dc: str = "25",
    ):
        self.device_id = device_id
        self.device_id_int = device_id_int
        self.username = username
        self.password = password
        self.host = host
        self.port = port
        self.sni = sni
        self.home_id = home_id
        self.room_id = room_id
        self.dc = dc or "25"
        self._cmd_topic, self._state_prefix = light_topics(device_id, self.dc)
        self.client: mqtt.Client | None = None
        self._connected = threading.Event()
        self._state_callback = None  # callable(topic, payload)
        self._connection_callback = None  # callable(is_connected: bool)
        # 凭据被拒标记：on_connect 置位，由集成 setup 据此刷新云端凭据重连
        self.credentials_rejected = False
        self.last_connect_reason = ""
        # 认证被拒次数与上次记日志时间：同一个原因最多每 10 分钟记一条 ERROR，
        # 否则后台无限重连会把这个错误刷成上百条（v2.3.4 实测 850+ 条）。
        self.reject_count = 0
        self._reject_logged_at = 0.0
        self._auth_failure_handler = None
        self._last_message: dict | None = None
        # 最近收到的原始消息（环形缓冲，供调试服务回显协议往返）
        self._recent: collections.deque = collections.deque(maxlen=100)
        # 当前色温（wv 0-1000，0=暖 1000=冷），初始自然白
        self._last_wv = DEFAULT_WV
        # 当前亮度（lc 0-255）：改色温时保持亮度不变
        self._last_lc = BRIGHTNESS_MAX

    def set_state_callback(self, cb):
        self._state_callback = cb

    @property
    def is_connected(self) -> bool:
        """当前是否已与 broker 建立连接。"""
        try:
            return bool(self.client and self.client.is_connected())
        except Exception:  # noqa: BLE001
            return False

    def set_auth_failure_handler(self, cb):
        """注册认证失败回调（在 paho 网络线程触发，回调内需自行切到事件循环线程）。"""
        self._auth_failure_handler = cb

    def set_connection_callback(self, cb):
        """连接状态变化回调（paho 线程调用，cb 内需自行调度回事件循环）。"""
        self._connection_callback = cb

    def _notify_connection(self, connected: bool) -> None:
        if not self._connection_callback:
            return
        try:
            self._connection_callback(connected)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("connection callback error: %s", err)

    # -- 连接 ----------------------------------------------------------------
    def connect(self) -> None:
        """建立 MQTT 连接并订阅状态 topics（阻塞，在 HA 执行器线程调用）。

        初次连接失败不抛异常：paho 网络循环已在后台运行，会自动重连；
        若重试 setup（ConfigEntryNotReady 后 HA 会重新 setup），复用已有 client，
        不重复创建连接线程。
        """
        if self.client is not None:
            # 已有 client：paho 后台自动重连中；连接成功后 on_connect 自动订阅 topics
            if self.client.is_connected():
                return
            if not self._connected.wait(timeout=15):
                _LOGGER.warning("jiachao mqtt 15 秒内未连上，后台继续重连中")
            return
        cid = f"{MQTT_CLIENT_ID_PREFIX}{self.device_id}_{random.randint(100000, 999999)}"
        # paho-mqtt 2.x 必须传 callback_api_version；1.x 不支持该参数 → 兼容写法
        try:
            client = mqtt.Client(
                mqtt.CallbackAPIVersion.VERSION2,
                client_id=cid,
                protocol=mqtt.MQTTv311,
                transport="tcp",
            )
        except (AttributeError, TypeError):
            client = mqtt.Client(
                client_id=cid,
                protocol=mqtt.MQTTv311,
                transport="tcp",
            )
        ctx = ssl.create_default_context()
        client.tls_set_context(ctx)
        client.tls_insecure_set(False)
        client.username_pw_set(self.username, self.password)
        # host 传域名（SNI），真实 broker 证书只对域名有效；IP 直连会证书校验失败
        host = self.sni or self.host

        def on_connect(cl, userdata, flags, rc, *args):
            # paho 1.x: rc 是 int CONNACK；paho 2.x VERSION2: rc 是 ReasonCode（v5 码）
            reason = _rc_name(rc)
            self.last_connect_reason = reason
            if _rc_is_success(rc):
                self.credentials_rejected = False
                self.last_connect_reason = ""
                self.reject_count = 0
                _LOGGER.debug("jiachao mqtt connected")
                self._connected.set()
                cl.subscribe(self._state_prefix, qos=0)
                _LOGGER.debug("subscribed %s", self._state_prefix)
                self._notify_connection(True)
                return
            if _rc_is_auth_failure(rc):
                self.credentials_rejected = True
                self.reject_count += 1
                now = time.monotonic()
                if self.reject_count == 1 or now - self._reject_logged_at >= 600:
                    self._reject_logged_at = now
                    _LOGGER.error(
                        "jiachao mqtt 认证被拒（%s），将回云端刷新凭据（累计 %d 次）",
                        reason, self.reject_count,
                    )
                else:
                    _LOGGER.debug(
                        "jiachao mqtt 认证被拒（%s，第 %d 次，日志已抑制）",
                        reason, self.reject_count,
                    )
                handler = self._auth_failure_handler
                if handler is not None:
                    try:
                        handler()
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("jiachao auth failure handler error: %s", err)
            else:
                _LOGGER.warning("jiachao mqtt connect 被拒: %s", reason)

        def on_disconnect(cl, userdata, *args):
            # 断线/重连期间清除连接事件：避免 connect() 复用分支误判"已连接"立即返回
            _LOGGER.debug("jiachao mqtt disconnected")
            self._connected.clear()
            self._notify_connection(False)

        def on_message(cl, userdata, msg):
            _LOGGER.debug("jiachao mqtt msg %s = %s", msg.topic, msg.payload[:500])
            payload_text = msg.payload.decode("utf-8", "replace")
            self._last_message = {"topic": msg.topic, "payload": payload_text}
            self._recent.append(
                {"at": time.monotonic(), "topic": msg.topic, "payload": payload_text}
            )
            if self._state_callback:
                try:
                    self._state_callback(self._last_message)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("state callback error: %s", err)

        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = on_message
        client.reconnect_delay_set(min_delay=5, max_delay=60)
        # 先启动网络循环再 connect：初次连接失败时 paho 会在后台按 reconnect_delay 自动重连，
        # 而不是一次失败后永远不重连（实体保留最后已知状态，连接恢复后回调自动刷新）
        client.loop_start()
        self.client = client
        try:
            client.connect(host, self.port, keepalive=60)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("jiachao mqtt 初次连接失败，后台自动重连中: %s", err)
        # 等待连接（最长 15 秒）；超时不代表失败——paho 仍在后台重连
        if not self._connected.wait(timeout=15):
            _LOGGER.warning("jiachao mqtt 15 秒内未连上，后台继续重连中")

    def update_credentials(self, username: str | None = None,
                           password: str | None = None,
                           host: str | None = None,
                           port: int | None = None,
                           sni: str | None = None) -> None:
        """凭据刷新后重建连接（阻塞，在 HA 执行器线程调用）。"""
        self.disconnect()
        if username:
            self.username = username
        if password is not None:
            self.password = password
        if host:
            self.host = host
        if port:
            self.port = port
        if sni:
            self.sni = sni
        self.credentials_rejected = False
        self.last_connect_reason = ""
        self._connected.clear()
        self.connect()

    def disconnect(self) -> None:
        if self.client:
            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self.client = None

    # -- 控制（真实协议，实测 2026-09-24） -------------------------------------
    def _publish(self, payload: dict) -> None:
        """下发命令。未连接时抛 JiaChaoNotConnected，避免命令被静默丢弃。"""
        if not self.client or not self.client.is_connected():
            raise JiaChaoNotConnected("家超设备未连接，命令未发送（连接恢复后请重试）")
        data = json.dumps({"m": {"req": payload}}, separators=(",", ":"))
        _LOGGER.debug("jiachao publish %s = %s", self._cmd_topic, data)
        info = self.client.publish(self._cmd_topic, data, qos=0)
        # QoS0 的 publish 在无连接时也可能返回 rc=MQTT_ERR_NO_CONN，一并视为失败
        if info is not None and getattr(info, "rc", 0) != 0:
            raise JiaChaoNotConnected(
                f"家超设备命令下发失败（rc={getattr(info, 'rc', 'unknown')}）"
            )

    def publish_raw(self, payload: str) -> None:
        """按原文下发一条命令（调试用：不做 {"m":{"req":...}} 封装，便于试探协议）。"""
        if not self.client or not self.client.is_connected():
            raise JiaChaoNotConnected("家超设备未连接，命令未发送（连接恢复后请重试）")
        _LOGGER.debug("jiachao publish raw = %s", payload)
        info = self.client.publish(self._cmd_topic, payload, qos=0)
        if info is not None and getattr(info, "rc", 0) != 0:
            raise JiaChaoNotConnected(
                f"家超设备命令下发失败（rc={getattr(info, 'rc', 'unknown')}）"
            )

    def recent_messages(self, since: float | None = None) -> list[dict]:
        """返回最近收到的状态消息（since 为 time.monotonic() 时间戳，可只取之后的）。"""
        items = list(self._recent)
        if since is None:
            return items
        return [m for m in items if m["at"] >= since]

    def _req(self, action: str, **fields) -> dict:
        req = {"a": action, "rand": random.randint(100000, 999999)}
        req.update(fields)
        return req

    def turn_on(self) -> int:
        """开灯（value_set mo=224）。"""
        self._publish(self._req("value_set", mo=CMD_OPEN_MODE))
        return 1

    def turn_off(self) -> int:
        """关灯（value_set mo=225）。"""
        self._publish(self._req("value_set", mo=CMD_CLOSE_MODE))
        return 1

    def set_brightness(self, brightness_0_255: int) -> int:
        """调亮度（value_set mo=129 lc=<0-255>，保持当前色温 wv）。"""
        b = max(0, min(BRIGHTNESS_MAX, int(brightness_0_255)))
        self._last_lc = b
        self._publish(self._req(
            "value_set", mo=CMD_NORMAL_MODE,
            lc=b, wv=self._last_wv, wh=CMD_WH_WHITE,
        ))
        return 1

    def set_last_brightness(self, brightness_0_255: int) -> None:
        """状态同步：记录设备实际亮度（供改色温时保持）。"""
        self._last_lc = max(0, min(BRIGHTNESS_MAX, int(brightness_0_255)))

    def set_last_color_temp(self, kelvin: int) -> None:
        """状态恢复：记录设备实际色温（供改亮度时保持），不下发命令。"""
        k = max(COLOR_TEMP_MIN_K, min(COLOR_TEMP_MAX_K, int(kelvin)))
        self._last_wv = max(0, min(
            WV_MAX,
            int(round((k - COLOR_TEMP_MIN_K) / (COLOR_TEMP_MAX_K - COLOR_TEMP_MIN_K) * WV_MAX)),
        ))

    def set_color_temp(self, kelvin: int) -> int:
        """调色温（暖→冷渐变）：kelvin 2700-6500 → wv 0-1000。

        用户实机确认：本灯为双色温灯，wv 是色温编码，非 RGB 彩色。
        亮度保持当前值（_last_lc），避免调色温时亮度跳变。
        """
        k = max(COLOR_TEMP_MIN_K, min(COLOR_TEMP_MAX_K, int(kelvin)))
        wv = int(round((k - COLOR_TEMP_MIN_K) / (COLOR_TEMP_MAX_K - COLOR_TEMP_MIN_K) * WV_MAX))
        wv = max(0, min(WV_MAX, wv))
        self._last_wv = wv
        self._publish(self._req(
            "value_set", mo=CMD_NORMAL_MODE,
            lc=self._last_lc, wv=wv, wh=CMD_WH_WHITE,
        ))
        return 1

    def set_color_temp_and_brightness(self, kelvin: int, brightness_0_255: int) -> int:
        """同时调色温 + 亮度（一次命令，避免两次 publish 导致设备闪烁/状态跳变）。"""
        k = max(COLOR_TEMP_MIN_K, min(COLOR_TEMP_MAX_K, int(kelvin)))
        wv = int(round((k - COLOR_TEMP_MIN_K) / (COLOR_TEMP_MAX_K - COLOR_TEMP_MIN_K) * WV_MAX))
        wv = max(0, min(WV_MAX, wv))
        b = max(0, min(BRIGHTNESS_MAX, int(brightness_0_255)))
        self._last_wv = wv
        self._last_lc = b
        self._publish(self._req(
            "value_set", mo=CMD_NORMAL_MODE,
            lc=b, wv=wv, wh=CMD_WH_WHITE,
        ))
        return 1
