"""Sign-in to Sunrun with a verification code."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SignIn, SunrunApi, SunrunApiError, SunrunAuthError
from .const import (
    CONF_EMAIL,
    CONF_PHONE,
    CONF_PROSPECT_ID,
    CONF_PTO_DATE,
    DEFAULT_TITLE,
    DOMAIN,
)
from .coordinator import token_data

_LOGGER = logging.getLogger(__name__)

CONF_CODE = "code"
CONF_CONTACT = "contact"
CONTACT_SCHEMA = vol.Schema({vol.Required(CONF_CONTACT): str})
CODE_SCHEMA = vol.Schema({vol.Required(CONF_CODE): str})


def parse_contact(text: str) -> dict[str, str] | None:
    """Return a US phone number or an email address by its key, or None."""
    text = text.strip()
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text):
        return {CONF_EMAIL: text}
    if re.fullmatch(r"[0-9+().\-\s]+", text):
        digits = re.sub(r"\D", "", text)
        if len(digits) == 10:
            digits = f"1{digits}"
        if len(digits) == 11 and digits.startswith("1"):
            return {CONF_PHONE: f"+{digits}"}
    return None


class SunrunConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the sign-in."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._api: SunrunApi | None = None
        # Either the phone number or the email address, by its key
        self._contact: dict[str, str] = {}

    async def _async_request_code(self) -> dict[str, str]:
        """Have Sunrun send a code. Returns errors for the form."""
        self._api = SunrunApi(async_get_clientsession(self.hass))
        try:
            await self._api.request_code(**self._contact)
        except SunrunApiError as err:
            _LOGGER.warning("Could not request a verification code: %s", err)
            return {"base": "cannot_connect"}
        return {}

    async def _async_sign_in(self, code: str) -> SignIn | dict[str, str]:
        """Sign in with the code. Returns errors for the form if that fails."""
        code = code.strip()
        if self._api is None or not re.fullmatch(r"[0-9]{6}", code):
            return {"base": "invalid_code"}
        try:
            return await self._api.sign_in(code, **self._contact)
        except SunrunAuthError:
            return {"base": "invalid_auth"}
        except SunrunApiError as err:
            _LOGGER.warning("Could not sign in: %s", err)
            return {"base": "cannot_connect"}

    def _show_code_form(self, step_id: str, errors: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(
            step_id=step_id,
            data_schema=CODE_SCHEMA,
            errors=errors,
            description_placeholders=self._placeholders,
        )

    @property
    def _placeholders(self) -> dict[str, str]:
        return {"contact": next(iter(self._contact.values()))}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the phone number or email address."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if contact := parse_contact(user_input[CONF_CONTACT]):
                self._contact = contact
                errors = await self._async_request_code()
                if not errors:
                    return await self.async_step_code()
            else:
                errors = {"base": "invalid_contact"}
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(CONTACT_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the code and create the entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._async_sign_in(user_input[CONF_CODE])
            if isinstance(result, SignIn):
                if not result.prospect_ids:
                    return self.async_abort(reason="no_system")
                prospect_id = result.prospect_ids[0]
                await self.async_set_unique_id(prospect_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=DEFAULT_TITLE,
                    data={
                        **self._contact,
                        CONF_PROSPECT_ID: prospect_id,
                        CONF_PTO_DATE: result.pto_date,
                        **token_data(result.tokens),
                    },
                )
            errors = result
        return self._show_code_form("code", errors)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start signing in again."""
        key = CONF_EMAIL if entry_data.get(CONF_EMAIL) else CONF_PHONE
        self._contact = {key: entry_data[key]}
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before sending a code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._async_request_code()
            if not errors:
                return await self.async_step_reauth_code()
        return self.async_show_form(
            step_id="reauth_confirm",
            errors=errors,
            description_placeholders=self._placeholders,
        )

    async def async_step_reauth_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the code and update the entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._async_sign_in(user_input[CONF_CODE])
            if isinstance(result, SignIn):
                entry = self._get_reauth_entry()
                if str(entry.data[CONF_PROSPECT_ID]) not in result.prospect_ids:
                    return self.async_abort(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry, data_updates=token_data(result.tokens)
                )
            errors = result
        return self._show_code_form("reauth_code", errors)
