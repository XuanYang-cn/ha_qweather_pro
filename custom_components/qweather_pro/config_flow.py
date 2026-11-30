"""QWeather (和风天气) 配置流实现."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_API_KEY
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from .clients import create_qweather_client
from .const import (
    DOMAIN,
    CONF_USE_TOKEN,
    CONF_LOCATION_ID,
    CONF_HOURLYSTEPS,
    CONF_DAILYSTEPS,
    CONF_UPDATE_INTERVAL,
    CONF_PROJECT_ID,
    CONF_ACCOUNT_SELECT,
    CONF_KEY_ID,
    CONF_PRIVATE_KEY,
    CONF_WARNING_LOCATION_QUERY,
    CONF_WARNING_LOCATION_COORDINATES,
    CONF_GIRD,
    CONF_CUSTOM_UI,
    DEFAULT_UPDATE_INTERVAL,
    LANGUAGE_MAP,
    LOGGER,
)
from .location import (
    QuantizedLocationMismatch,
    async_quantize_and_verify_location,
    async_quantize_and_verify_warning_jurisdiction,
    city_candidate_for_district,
    is_district_location_candidate,
    quantize_coordinates,
    quantize_location_input,
    warning_jurisdiction_config,
)


def first_version_options(options: dict[str, Any]) -> dict[str, Any]:
    """Force the first fork version onto its fixed data and UI contract."""
    return {
        **options,
        CONF_UPDATE_INTERVAL: DEFAULT_UPDATE_INTERVAL,
        CONF_DAILYSTEPS: "7",
        CONF_HOURLYSTEPS: "24",
        CONF_GIRD: False,
        CONF_CUSTOM_UI: False,
    }


def first_version_auth_data(data: dict[str, Any]) -> dict[str, Any]:
    """Require the account-specific JWT/Ed25519 path for new configuration."""
    normalized = {
        **data,
        CONF_USE_TOKEN: True,
    }
    normalized.pop(CONF_API_KEY, None)
    return normalized


def first_version_reconfigure_data(
    existing: Mapping[str, Any],
    updates: dict[str, Any],
) -> dict[str, Any]:
    """Merge reconfiguration data before removing legacy API-key credentials."""
    return first_version_auth_data({**existing, **updates})


def private_key_for_flow(
    generated_private_key: str,
    user_input: Mapping[str, Any],
) -> str:
    """Accept a locally provisioned Ed25519 PEM key from the configuration flow."""
    provided_private_key = user_input.get(CONF_PRIVATE_KEY)
    if not isinstance(provided_private_key, str) or not provided_private_key.strip():
        return generated_private_key
    provided_private_key = provided_private_key.strip()
    try:
        parsed_key = serialization.load_pem_private_key(
            provided_private_key.encode("utf-8"),
            password=None,
        )
    except (TypeError, ValueError) as error:
        raise ValueError("The provisioned QWeather private key is invalid") from error
    if not isinstance(parsed_key, ed25519.Ed25519PrivateKey):
        raise ValueError("The provisioned QWeather private key is not Ed25519")
    return provided_private_key


def private_key_selector() -> selector.TextSelector:
    """Return the multi-line selector used to submit a PEM private key."""
    return selector.TextSelector(
        selector.TextSelectorConfig(
            multiline=True,
            type=selector.TextSelectorType.PASSWORD,
        )
    )


class QWeatherConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """处理和风天气的配置流."""

    VERSION = 1
    _RECONFIGURE_WARNING = "warning_jurisdiction"
    _RECONFIGURE_CONNECTION = "weather_connection"

    def __init__(self) -> None:
        """初始化临时变量."""
        self._temp_data: dict[str, Any] = {}
        self._discovered_locations: list[dict[str, Any]] = []
        self._warning_location_candidates: list[dict[str, Any]] = []
        self._generated_private_key: str | None = None
        self._generated_public_key: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> QWeatherOptionsFlow:
        """获取并关联选项流."""
        return QWeatherOptionsFlow()

    def _generate_key_pair_sync(self) -> tuple[str, str]:
        """同步生成 JWT 密钥对."""
        private_key = ed25519.Ed25519PrivateKey.generate()
        private_bytes = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        public_bytes = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        return private_bytes.decode("utf-8"), public_bytes.decode("utf-8")

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """入口步骤：决定是新建还是复用账号."""
        existing_entries = [
            entry
            for entry in self._async_current_entries()
            if entry.data.get(CONF_USE_TOKEN)
        ]

        # 如果是第一次添加，直接走新建流程
        if not existing_entries:
            return await self.async_step_setup(user_input)

        # 如果已存在实例，显示“引导页”
        if user_input is not None:
            selection = user_input.get(CONF_ACCOUNT_SELECT)
            if selection == "new_account":
                return await self.async_step_setup()

            # 【复用逻辑】记住选中的 entry_id
            self._temp_data["reuse_from"] = selection
            return await self.async_step_reuse_location()

        # 构造“复用或新建”的选择列表
        account_options = [{"value": "new_account", "label": "Add New Account"}]
        for entry in existing_entries:
            # 标签直接显示为：复用 [城市名] 的账号
            account_options.append({"value": entry.entry_id, "label": entry.title})

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ACCOUNT_SELECT, default="new_account"
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=account_options,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            translation_key="account_selection",
                        )
                    )
                }
            ),
        )

    async def async_step_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """标准设置页面."""
        if user_input is not None:
            self._temp_data.update(first_version_auth_data(user_input))
            return await self.async_step_jwt_setup()

        default_location = quantize_coordinates(
            self.hass.config.longitude,
            self.hass.config.latitude,
        )
        return self.async_show_form(
            step_id="setup",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): selector.TextSelector(),
                    vol.Required(
                        CONF_LOCATION_ID, default=default_location
                    ): selector.TextSelector(),
                }
            ),
            description_placeholders={
                "qweather_console": "https://console.qweather.com"
            },
        )

    async def async_step_reuse_location(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """复用模式下的精简表单：只显示原有的位置输入框."""
        if user_input is not None:
            # 从选中的旧条目中提取认证信息
            reuse_id = self._temp_data["reuse_from"]
            old_entry = next(
                e for e in self._async_current_entries() if e.entry_id == reuse_id
            )

            # 合并凭据到临时数据
            self._temp_data.update(old_entry.data)
            self._temp_data[CONF_LOCATION_ID] = user_input[CONF_LOCATION_ID]

            return await self._async_search_location(self._temp_data)

        # 沿用原有的位置输入框定义
        return self.async_show_form(
            step_id="reuse_location",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LOCATION_ID): selector.TextSelector(),
                }
            ),
        )

    async def async_step_jwt_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """JWT 身份验证步骤."""
        if not self._generated_private_key:
            (
                self._generated_private_key,
                self._generated_public_key,
            ) = await self.hass.async_add_executor_job(self._generate_key_pair_sync)

        if user_input is not None:
            try:
                private_key = private_key_for_flow(
                    self._temp_data.get(CONF_PRIVATE_KEY, self._generated_private_key),
                    user_input,
                )
            except ValueError:
                return self.async_show_form(
                    step_id="jwt_setup",
                    data_schema=self._get_schema(
                        {
                            **self._temp_data,
                            **user_input,
                            CONF_USE_TOKEN: True,
                        }
                    ),
                    errors={"base": "invalid_private_key"},
                    description_placeholders={
                        "public_key": self._generated_public_key,
                        "qweather_console": "https://console.qweather.com",
                    },
                )
            self._temp_data.update(
                {
                    **user_input,
                    CONF_PRIVATE_KEY: private_key,
                }
            )
            return await self._async_search_location(self._temp_data)

        return self.async_show_form(
            step_id="jwt_setup",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PROJECT_ID): selector.TextSelector(),
                    vol.Required(CONF_KEY_ID): selector.TextSelector(),
                    vol.Optional(CONF_PRIVATE_KEY): private_key_selector(),
                }
            ),
            description_placeholders={
                "public_key": self._generated_public_key,
                "qweather_console": "https://console.qweather.com",
            },
        )

    async def _async_search_location(self, config_data: dict[str, Any]) -> FlowResult:
        """核心搜索逻辑：验证 Host 并抓取城市候选项."""
        errors: dict[str, str] = {}
        user_host = config_data[CONF_HOST].strip()
        raw_loc = quantize_location_input(config_data[CONF_LOCATION_ID])

        # 检查过期域名
        deprecated_domains = [
            "api.qweather.com",
            "devapi.qweather.com",
            "geoapi.qweather.com",
        ]
        if any(domain in user_host for domain in deprecated_domains):
            errors["base"] = "api_host_deprecated"

        if not errors:
            api = create_qweather_client(self.hass, config_data)

            try:
                # 获取系统语言进行本地化搜索
                ha_lang = self.hass.config.language
                qweather_lang = LANGUAGE_MAP.get(ha_lang, "en")

                res = await api.city_lookup(raw_loc, lang=qweather_lang)
                api_code = res.get("code")  # 获取 API 状态码

                if api_code == "200" and res.get("location"):
                    self._discovered_locations = res["location"]
                    if len(self._discovered_locations) == 1:
                        return await self._async_verify_and_create(
                            self._discovered_locations[0]
                        )
                    return await self.async_step_select_location()

                # --- 精细化错误分类 ---
                if api_code == "400":
                    # 细分：是参数错误还是找不到位置
                    error_title = res.get("error_detail", "")
                    if "Location" in error_title:
                        errors["base"] = "location_not_found"
                    else:
                        errors["base"] = "invalid_parameter"
                elif api_code == "401":
                    errors["base"] = "invalid_auth"
                elif api_code == "403":
                    # 细分：是没钱了还是 Host 填错了
                    error_title = res.get("error_detail", "")
                    if "Host" in error_title:
                        errors["base"] = "invalid_host"
                    elif "Credit" in error_title or "Overdue" in error_title:
                        errors["base"] = "no_credit"
                    else:
                        errors["base"] = "forbidden"
                elif api_code == "404":
                    errors["base"] = "not_found"
                elif api_code == "429":
                    errors["base"] = "too_many_requests"
                elif api_code == "500":
                    errors["base"] = "server_error"
                else:
                    errors["base"] = "cannot_connect"

            except Exception as err:
                LOGGER.error(
                    "Unable to validate the configured QWeather API host (%s)",
                    type(err).__name__,
                )
                errors["base"] = "cannot_connect"

        # 确定出错时应该回退到哪个步骤
        if self.source == config_entries.SOURCE_RECONFIGURE:
            step_id = "reconfigure_connection"
        elif "reuse_from" in self._temp_data:
            step_id = "reuse_location"
        else:
            step_id = "setup"

        # 如果是 JWT 模式且还在配置阶段，回退到 jwt_setup
        if config_data.get(CONF_USE_TOKEN) and step_id != "reuse_location":
            # 注意：如果 reconfigure 过程中 JWT 校验失败，通常也应该回退到 jwt_setup 重新输入 ID
            step_id = "jwt_setup"

        return self.async_show_form(
            step_id=step_id, data_schema=self._get_schema(config_data), errors=errors
        )

    async def async_step_select_location(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """让用户从多个搜索结果中确认城市."""
        if user_input is not None:
            location = next(
                loc
                for loc in self._discovered_locations
                if loc["id"] == user_input["location_index"]
            )
            return await self._async_verify_and_create(location)

        # 构造易读的选择列表
        options = [
            {
                "value": loc["id"],
                "label": f"{loc['name']} ({loc['adm2']}, {loc['adm1']}, {loc['country']})",
            }
            for loc in self._discovered_locations
        ]

        return self.async_show_form(
            step_id="select_location",
            data_schema=vol.Schema(
                {
                    vol.Required("location_index"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options, mode=selector.SelectSelectorMode.LIST
                        )
                    )
                }
            ),
        )

    async def _async_search_warning_location(self, query: str) -> FlowResult:
        """Find district candidates without altering the weather-data location."""
        entry = self._get_reconfigure_entry()
        api = create_qweather_client(self.hass, entry.data)
        language = LANGUAGE_MAP.get(self.hass.config.language, "en")
        try:
            response = await api.city_lookup(query.strip(), lang=language)
        except Exception as error:
            LOGGER.error(
                "Unable to search QWeather warning jurisdictions (%s)",
                type(error).__name__,
            )
            return self.async_show_form(
                step_id="reconfigure",
                data_schema=self._warning_location_query_schema(query),
                errors={"base": "cannot_connect"},
            )
        candidates = response.get("location") if response.get("code") == "200" else None
        if not isinstance(candidates, list):
            return self.async_show_form(
                step_id="reconfigure",
                data_schema=self._warning_location_query_schema(query),
                errors={"base": "location_not_found"},
            )
        self._warning_location_candidates = [
            candidate
            for candidate in candidates
            if isinstance(candidate, dict) and is_district_location_candidate(candidate)
        ]
        if not self._warning_location_candidates:
            return self.async_show_form(
                step_id="reconfigure",
                data_schema=self._warning_location_query_schema(query),
                errors={"base": "location_not_found"},
            )
        return await self.async_step_select_warning_location()

    @staticmethod
    def _warning_location_label(candidate: Mapping[str, Any]) -> str:
        """Display a district candidate with its city and country hierarchy."""
        values = (candidate.get("name"), candidate.get("adm2"), candidate.get("country"))
        return " · ".join(str(value).strip() for value in values if str(value).strip())

    @staticmethod
    def _warning_location_query_schema(query: str | None = None) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(CONF_WARNING_LOCATION_QUERY, default=query or ""): (
                    selector.TextSelector()
                )
            }
        )

    async def async_step_select_warning_location(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm a district and derive its parent city from provider metadata."""
        if user_input is not None:
            selected_id = user_input.get("location_index")
            district = next(
                (
                    candidate
                    for candidate in self._warning_location_candidates
                    if candidate.get("id") == selected_id
                ),
                None,
            )
            if district is None:
                return self.async_abort(reason="warning_location_not_found")
            entry = self._get_reconfigure_entry()
            api = create_qweather_client(self.hass, entry.data)
            language = LANGUAGE_MAP.get(self.hass.config.language, "en")
            try:
                city_query = str(district.get("adm2") or "").strip()
                response = await api.city_lookup(city_query, lang=language)
                candidates = response.get("location") if response.get("code") == "200" else []
                city = city_candidate_for_district(candidates, district)
                coordinates = await async_quantize_and_verify_warning_jurisdiction(
                    api,
                    district,
                    language=language,
                )
                jurisdiction_data = warning_jurisdiction_config(district, city)
                jurisdiction_data[CONF_WARNING_LOCATION_COORDINATES] = coordinates
            except (QuantizedLocationMismatch, ValueError, TypeError):
                return self.async_abort(reason="warning_location_not_found")
            return self.async_update_reload_and_abort(
                entry,
                data={**entry.data, **jurisdiction_data},
            )

        options = [
            {
                "value": candidate.get("id"),
                "label": self._warning_location_label(candidate),
            }
            for candidate in self._warning_location_candidates
            if isinstance(candidate.get("id"), str) and candidate.get("id")
        ]
        return self.async_show_form(
            step_id="select_warning_location",
            data_schema=vol.Schema(
                {
                    vol.Required("location_index"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def _async_verify_and_create(
        self, location_info: dict[str, Any]
    ) -> FlowResult:
        """实现地理数据标准化，锁定物理 ID 并创建条目."""
        qweather_lang = LANGUAGE_MAP.get(self.hass.config.language, "en")
        try:
            normalized_coords = await async_quantize_and_verify_location(
                create_qweather_client(self.hass, self._temp_data),
                location_info,
                language=qweather_lang,
            )
        except QuantizedLocationMismatch:
            LOGGER.warning(
                "QWeather quantized location left the selected warning jurisdiction"
            )
            return self.async_abort(reason="quantized_location_mismatch")

        # 新临时数据
        self._temp_data[CONF_LOCATION_ID] = normalized_coords
        city_title = location_info["name"]

        # 锁定物理唯一 ID
        unique_id = f"qw_{normalized_coords.replace(',', '_')}"
        await self.async_set_unique_id(unique_id)

        if self.source == config_entries.SOURCE_RECONFIGURE:
            reconfigure_entry = self._get_reconfigure_entry()
            if reconfigure_entry.unique_id != unique_id:
                self._abort_if_unique_id_configured()
            return self.async_update_reload_and_abort(
                reconfigure_entry,
                title=city_title,
                unique_id=unique_id,
                data=self._temp_data,
            )

        self._abort_if_unique_id_configured()

        # 创建集成条目
        return self.async_create_entry(
            title=city_title,
            data=self._temp_data,
            options=first_version_options(
                {
                    CONF_UPDATE_INTERVAL: DEFAULT_UPDATE_INTERVAL,
                    CONF_DAILYSTEPS: "7",
                    CONF_HOURLYSTEPS: "24",
                }
            ),
        )

    def _get_schema(self, data: dict) -> vol.Schema:
        """获取带有当前数据的 Schema 用于错误回显."""
        # 复用模式下的回显
        if "reuse_from" in self._temp_data:
            return vol.Schema(
                {
                    vol.Required(
                        CONF_LOCATION_ID, default=data.get(CONF_LOCATION_ID)
                    ): selector.TextSelector()
                }
            )

        # JWT 模式下的回显
        if data.get(CONF_USE_TOKEN):
            return vol.Schema(
                {
                    vol.Required(
                        CONF_PROJECT_ID, default=data.get(CONF_PROJECT_ID)
                    ): selector.TextSelector(),
                    vol.Required(
                        CONF_KEY_ID, default=data.get(CONF_KEY_ID)
                    ): selector.TextSelector(),
                    vol.Optional(CONF_PRIVATE_KEY): private_key_selector(),
                }
            )

        # 普通 setup 模式下的全量回显
        return vol.Schema(
            {
                vol.Required(
                    CONF_HOST, default=data.get(CONF_HOST)
                ): selector.TextSelector(),
                vol.Required(
                    CONF_LOCATION_ID, default=data.get(CONF_LOCATION_ID)
                ): selector.TextSelector(),
                vol.Required(
                    CONF_USE_TOKEN, default=data.get(CONF_USE_TOKEN)
                ): selector.BooleanSelector(),
                vol.Optional(
                    CONF_API_KEY, default=data.get(CONF_API_KEY)
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )

    @classmethod
    def _reconfigure_target_schema(cls) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required("reconfigure_target", default=cls._RECONFIGURE_WARNING): (
                    selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": cls._RECONFIGURE_WARNING,
                                    "label": "Warning jurisdiction",
                                },
                                {
                                    "value": cls._RECONFIGURE_CONNECTION,
                                    "label": "Weather connection",
                                },
                            ],
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    )
                )
            }
        )

    async def async_step_reconfigure_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Preserve credential and weather-location reconfiguration for old entries."""
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            self._temp_data = first_version_reconfigure_data(entry.data, user_input)
            return await self.async_step_jwt_setup()
        return self.async_show_form(
            step_id="reconfigure_connection",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=entry.data.get(CONF_HOST, "")):
                    selector.TextSelector(),
                    vol.Required(
                        CONF_LOCATION_ID,
                        default=entry.data.get(CONF_LOCATION_ID, ""),
                    ): selector.TextSelector(),
                }
            ),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose whether to reconfigure warning jurisdiction or connection data."""
        if user_input is not None:
            # Accept a query here as well so a form resubmission never loses the
            # warning-location path while showing its validation error.
            query = user_input.get(CONF_WARNING_LOCATION_QUERY)
            if isinstance(query, str):
                if not query.strip():
                    return self.async_show_form(
                        step_id="reconfigure",
                        data_schema=self._warning_location_query_schema(),
                        errors={CONF_WARNING_LOCATION_QUERY: "required"},
                    )
                return await self._async_search_warning_location(query)
            target = user_input.get("reconfigure_target")
            if target == self._RECONFIGURE_WARNING:
                return self.async_show_form(
                    step_id="reconfigure",
                    data_schema=self._warning_location_query_schema(),
                )
            if target == self._RECONFIGURE_CONNECTION:
                return await self.async_step_reconfigure_connection()

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._reconfigure_target_schema(),
            errors={"reconfigure_target": "required"} if user_input is not None else None,
        )


class QWeatherOptionsFlow(config_entries.OptionsFlow):
    """处理已安装集成的 UI 选项配置."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """选项配置主界面."""
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data=first_version_options(user_input),
            )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({}),
        )
