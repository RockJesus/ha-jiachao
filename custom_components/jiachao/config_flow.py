"""家超智能灯配置流程：账号密码登录 →（如需）短信验证码 → 选择设备。

发布版说明（v1.5.0）：
  - 每个用户【独立设备 UUID】：留空时自动随机生成并持久化，
    首次登录需短信验证码（发到该用户自己的手机），成功后该 UUID 绑定信任，之后免验证码。
  - 高级用户可填自己家超 App 的设备 uuid（抓包获取），密码登录直接免验证码。
  - 不内置任何固定 uuid，避免公开账号的信任关系被其他用户污染。
"""
from __future__ import annotations

import logging
import uuid

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import JiaChaoAPI, JiaChaoCodeRequiredError

# HA 2024.1 的 config_entries 里没有 SOURCE_RECONFIGURE（更晚版本才加入），
# 直接取属性会在旧版本上抛 AttributeError，导致新建配置流程崩溃。
# 这里用常量兜底：缺失时退化为 "reconfigure" 字面量，保证旧版本可用。
SOURCE_RECONFIGURE = getattr(
    config_entries, "SOURCE_RECONFIGURE", "reconfigure"
)
from .const import (
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_DEVICE_ID,
    CONF_DEVICE_UUID,
    CONF_SMS_CODE,
    CONF_SCAN_INTERVAL,
    DEFAULT_TRUST_UUID,
    DOMAIN,
    DOMAIN_TITLE,
    DEFAULT_SCAN_INTERVAL,
    is_device_supported,
    device_label,
)

_LOGGER = logging.getLogger(__name__)


class JiaChaoConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """家超集成配置流。"""

    VERSION = 1

    def __init__(self):
        self._api: JiaChaoAPI | None = None
        self._token: str = ""
        self._username: str = ""
        self._password: str = ""
        self._user_id: str = ""
        self._device_uuid: str = ""
        self._devices: list[dict] = []

    # -- 第一步：账号密码 ------------------------------------------------
    async def async_step_user(self, user_input=None):
        """第一步：家超账号密码登录。

        设备 UUID 可留空（自动随机生成，每个用户独立）；
        高级用户可填自己 App 的设备 uuid 直接免验证码。
        若服务器要求短信验证（code=479），自动触发验证码并进入第二步。
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            self._api = JiaChaoAPI(async_get_clientsession(self.hass))
            self._username = user_input.get(CONF_USERNAME, "").strip()
            self._password = user_input.get(CONF_PASSWORD, "")
            # reauth/reconfigure：沿用已保存的 device_uuid（保持短信验证码信任，避免重新验证）
            saved_uuid = ""
            entry = self.hass.config_entries.async_get_entry(
                self.context.get("entry_id", "")
            )
            if entry is not None:
                saved_uuid = str(entry.data.get("device_uuid", "") or "")
            # 用户填了 uuid 用用户的；否则沿用已保存的；否则生成独立随机 uuid
            self._device_uuid = (
                (user_input.get(CONF_DEVICE_UUID) or "").strip()
                or saved_uuid
                or DEFAULT_TRUST_UUID
                or str(uuid.uuid4())
            )
            try:
                login_result = await self._api.login(
                    self._username, self._password,
                    uuid_val=self._device_uuid,
                )
                self._token = login_result.get("token", "")
                self._user_id = login_result.get("userId", "")
            except JiaChaoCodeRequiredError:
                # 新设备需要短信二次验证：触发验证码，进入第二步
                try:
                    await self._api.request_login_code(self._username, self._device_uuid)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("request_login_code error: %s", err)
                    errors["base"] = "code_send_failed"
                if not errors:
                    return await self.async_step_code()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("login error: %s", err)
                errors["base"] = "invalid_auth"
            if not errors and self._token:
                return await self._proceed_to_device()
            if not errors:
                errors["base"] = "invalid_auth"

        schema = vol.Schema({
            vol.Required(CONF_USERNAME): str,
            vol.Required(CONF_PASSWORD): str,
            vol.Optional(CONF_DEVICE_UUID, default=""): str,
        })
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={"title": DOMAIN_TITLE},
        )

    # -- 第二步：短信验证码 ------------------------------------------------
    async def async_step_code(self, user_input=None):
        """第二步：输入手机收到的短信验证码完成登录。"""
        errors: dict[str, str] = {}
        if user_input is not None:
            sms_code = user_input.get(CONF_SMS_CODE, "").strip()
            try:
                login_result = await self._api.login_with_code(
                    self._username, sms_code, uuid_val=self._device_uuid,
                )
                self._token = login_result.get("token", "")
                self._user_id = login_result.get("userId", "")
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("code login error: %s", err)
                errors["base"] = "invalid_code"
            if self._token:
                return await self._proceed_to_device()

        schema = vol.Schema({
            vol.Required(CONF_SMS_CODE): str,
        })
        return self.async_show_form(
            step_id="code",
            data_schema=schema,
            errors=errors,
            description_placeholders={"title": DOMAIN_TITLE},
        )

    # -- 设备选择 -----------------------------------------------------------
    async def _proceed_to_device(self):
        try:
            self._devices = await self._api.get_devices()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("device list error: %s", err)
            self._devices = []
        if not self._devices:
            # async_show_form 非协程：直接返回表单结果，不能 await（frenck 审核 v2.2.6 修复）
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema({
                    vol.Required(CONF_USERNAME): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Optional(CONF_DEVICE_UUID, default=self._device_uuid or ""): str,
                }),
                errors={"base": "no_devices"},
                description_placeholders={"title": DOMAIN_TITLE},
            )
        # 全部设备列出（含待支持型号，标注后由 device 步骤校验）；不支持的型号
        # 选择后给出明确提示，避免"账号下有设备但列表为空"的困惑
        return await self.async_step_device()

    async def async_step_device(self, user_input=None):
        """选择要接入的家超设备（列出全部设备，标注支持状态）。"""
        errors: dict[str, str] = {}
        if user_input is not None:
            dev_id = user_input.get(CONF_DEVICE_ID, "")
            device = next((d for d in self._devices if str(d.get("ID", "")) == dev_id), None)
            if device is None:
                errors["base"] = "device_not_found"
            elif not is_device_supported(device):
                # 该型号协议尚未实现（待抓包扩展）——明确提示，不静默通过
                errors["base"] = "device_unsupported"
            else:
                user_id = self._user_id
                if not user_id:
                    try:
                        info = await self._api.get_user_info()
                        user_id = str(info.get("userId", info.get("uid", "")))
                    except Exception:  # noqa: BLE001
                        pass

                data = {
                    "token": self._token,
                    "username": self._username,
                    "password": self._password,
                    "user_id": user_id,
                    "device_id": dev_id,
                    "device_uuid": self._device_uuid,
                    "_device": device,
                }
                if self.source == config_entries.SOURCE_REAUTH:
                    # 重新认证：更新现有 entry 并立即重载（frenck 审核 v2.2.6 修复：
                    # 旧版只存 token 不重载，集成保持 AuthFailed 错误态直到 HA 重启）
                    entry = self.hass.config_entries.async_get_entry(
                        self.context.get("entry_id", "")
                    )
                    if entry is not None:
                        # async_update_reload_and_abort 是 @callback 同步方法，返回 abort 结果
                        # （不是协程，不能 await，且必须 return 终止 flow，否则会继续执行创建逻辑）
                        return self.async_update_reload_and_abort(
                            entry,
                            data=data,
                            unique_id=dev_id,
                            reason="reauth_successful",
                        )

                if self.source == SOURCE_RECONFIGURE:
                    # 重新配置：更新现有 entry 并立即重载
                    entry = self.hass.config_entries.async_get_entry(
                        self.context.get("entry_id", "")
                    )
                    if entry is not None:
                        return self.async_update_reload_and_abort(
                            entry,
                            data=data,
                            unique_id=dev_id,
                            reason="reconfigure_successful",
                        )

                # unique_id 防重复配置：仅新配置时检查，同一设备只允许一个 entry
                await self.async_set_unique_id(dev_id)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=f"家超 {device.get('alias') or device.get('name') or '智能灯'}",
                    data=data,
                    options={
                        CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                    },
                )

        supported_n = sum(1 for d in self._devices if is_device_supported(d))
        dev_choices = {
            str(d.get("ID", "")): (
                device_label(d)
                if is_device_supported(d)
                else f"{device_label(d)}（待支持，暂不可接入）"
            )
            for d in self._devices
        }
        schema = vol.Schema({
            vol.Required(CONF_DEVICE_ID): vol.In(dev_choices),
        })
        return self.async_show_form(
            step_id="device",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "title": DOMAIN_TITLE,
                "total": str(len(self._devices)),
                "supported": str(supported_n),
            },
        )

    async def async_step_reauth(self, user_input=None):
        """重新认证：token 失效时复用登录流程，成功后更新现有 entry。"""
        return await self.async_step_user(user_input)

    async def async_step_reconfigure(self, user_input=None):
        """重新配置：复用登录流程，成功后更新现有 entry。"""
        return await self.async_step_user(user_input)

    async def async_step_import(self, import_config):
        """支持 yaml 导入（可选）。"""
        return await self.async_step_user(import_config)
