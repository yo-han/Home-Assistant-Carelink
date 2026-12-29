"""
Carelink Client library
Description:
  This library implements a client for the Medtronic Carelink API.
  It is a port of the original Java client by Bence Szász:
  https://github.com/benceszasz/CareLinkJavaClient
Authors:
  Ondrej Wisniewski (ondrej.wisniewski *at* gmail.com)
  Johan Kuijt (github *at* w3f.nl)
Changelog:
  09/05/2021 - Initial public release (Ondrej)
  06/06/2021 - Add check for expired token (Ondrej)
  19/09/2022 - Check for general BLE device family to support 770G (Ondrej)
  28/11/2022 - Async version of the library and console test option (Johan)
  29/11/2022 - Pylint problem modifications (Johan)
  17/10/2026 - Send appVersion and os in the display/message body (fixes HTTP 206 "Upgrade application")
Copyright 2021-2022, Ondrej Wisniewski
"""

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import tempfile
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path

try:
    import httpx
except ModuleNotFoundError as error:
    if error.name != "httpx":
        raise
    # Running this file directly skips Home Assistant's httpx2 alias.
    import httpx2 as httpx

# Older Home Assistant hosts run Python versions before datetime.UTC (3.11).
UTC = timezone(timedelta(0))

# Version string
VERSION = "0.4"

# Constants
# Keep the existing 20-minute renewal window separate from actual JWT expiry.
TOKEN_RENEWAL_WINDOW = timedelta(minutes=20)
AUTH_FILE_PREFIX = "carelink_logindata"
LEGACY_AUTH_FILE = "custom_components/carelink/logindata.json"
SHARED_AUTH_FILE = f"{AUTH_FILE_PREFIX}.json"
CARELINK_CONFIG_URL = (
    "https://clcloud.minimed.eu/connect/carepartner/v13/discover/android/3.6"
)
# Minimum app version the Cumulus display/message endpoint accepts in the request body
CARELINK_APP_VERSION = "3.8"
AUTH_ERROR_CODES = [401, 403]
MAX_LOGIN_FILE_BYTES = 64 * 1024

DEBUG = False

_LOGGER = logging.getLogger(__name__)


def login_fields(data):
    """Keep only the fields needed for Auth0 or MAG sign-in and renewal."""
    if not isinstance(data, dict):
        raise TypeError
    required = ("access_token", "refresh_token", "client_id")
    credentials = {}
    for key in (*required, "client_secret", "mag-identifier"):
        value = data.get(key)
        if key not in required and value in (None, ""):
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError
        credentials[key] = value.strip()
    return credentials


def read_login_file(filename, *, limit=False):
    """Bound untrusted imports while preserving existing local login files."""
    with Path(filename).open("rb") as file:
        contents = file.read(MAX_LOGIN_FILE_BYTES + 1 if limit else -1)
    if limit and len(contents) > MAX_LOGIN_FILE_BYTES:
        raise ValueError
    return login_fields(json.loads(contents.decode("utf-8-sig")))


def save_login_data(filename, data):
    """Replace a private credential file atomically, including after token rotation."""
    path = Path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, mode="w", delete=False
        ) as file:
            temporary = Path(file.name)
            json.dump(data, file, indent=4)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def redacted_exception(error: Exception) -> Exception:
    """Keep the stack and error class without the message, notes or chained errors."""
    return Exception(type(error).__name__).with_traceback(error.__traceback__)


def printdbg(msg):
    """Debug logger/print function"""
    _LOGGER.debug("Carelink API: %s", msg)

    if DEBUG:
        print(msg)


class CarelinkUnavailable(Exception):
    """CareLink could not complete a request. A later poll can retry."""

    def __init__(self, *, retry_after: int | None = None, unreachable: bool = False):
        super().__init__()
        self.retry_after = retry_after
        self.unreachable = unreachable


def _http_date(value: str, now: datetime) -> datetime | None:
    """Accept the three HTTP-date forms in RFC 9110 section 5.6.7."""
    date = parsedate_to_datetime(value)
    if date.tzinfo is None:
        # The asctime form has a space-padded day and no explicit zone.
        return date.replace(tzinfo=UTC) if date.ctime() == value else None
    if format_datetime(date, usegmt=True) == value:
        return date

    # RFC 850 has a two-digit year. Only today and tomorrow are in range.
    for year in (now.year, now.year + 1):
        if date.year % 100 != year % 100:
            continue
        date = date.replace(year=year)
        weekday = (
            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday",
            "Saturday",
            "Sunday",
        )[date.weekday()]
        _, day, month, _, clock, zone = format_datetime(date, usegmt=True).split()
        if value == f"{weekday}, {day}-{month}-{year % 100:02d} {clock} {zone}":
            return date
    return None


def retry_delay(header: str | None, now: datetime) -> int | None:
    """Parse delay seconds or an HTTP date within HA's one-day setup limit."""
    if not header:
        return None
    value = header.strip()
    if value.isascii() and value.isdecimal():
        value = value.lstrip("0")
        if not value or len(value) > 5:
            return None
        delay = int(value)
    else:
        try:
            date = _http_date(value, now)
            if date is None:
                return None
            delay = math.ceil((date - now).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None
    return delay if 0 < delay <= 86400 else None


class CarelinkAuthRejected(Exception):
    """The token endpoint definitively rejected a refresh grant."""


def _invalid_grant(response):
    """OAuth 2.0 section 5.2 uses 400. Auth0 also returns 403 for invalid_grant."""
    media_type = response.headers.get("content-type", "").partition(";")[0]
    if (
        response.status_code not in (400, 403)
        or response.request.method != "POST"
        or media_type.strip().lower() != "application/json"
    ):
        return False

    # Python's decoder accepts duplicate keys and non-JSON numbers by default.
    # An ambiguous response must never interrupt automatic recovery.
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate response field")
        return fields

    def reject_constant(_):
        raise ValueError("Invalid response number")

    try:
        error = response.json(
            object_pairs_hook=unique_fields, parse_constant=reject_constant
        )
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(error, dict)
        and error.get("error") == "invalid_grant"
        and isinstance(error.get("error_description", ""), str)
        and isinstance(error.get("error_uri", ""), str)
        and not {"access_token", "refresh_token"}.intersection(error)
    )


# Entries may share a rotating grant. Keep only the in-flight exchange, never
# the result of a previous refresh or a response from a different provider.
_refreshes = {}


async def same_origin_request(
    client, method, url, headers, params, *, redirect_allowed=None, **body
):
    """Check each destination before following HTTPX's prepared redirect."""
    origin = httpx.URL(url)
    send = client.get if method == "GET" else client.post
    response = await send(
        origin,
        headers=headers,
        params=params,
        **body,
        follow_redirects=False,
        timeout=30,
    )
    for _ in range(client.max_redirects):
        if (
            response.status_code not in (301, 302, 303, 307, 308)
            or not response.next_request
            or (redirect_allowed is not None and not redirect_allowed())
        ):
            return response
        target = response.next_request.url
        if (target.scheme, target.raw_host, target.port) != (
            origin.scheme,
            origin.raw_host,
            origin.port,
        ) or (target.userinfo and target.userinfo != origin.userinfo):
            return response
        response = await client.send(response.next_request, follow_redirects=False)
    if response.next_request:
        raise httpx.TooManyRedirects("Too many redirects", request=response.request)
    return response


class CarelinkSelectionRequired(CarelinkUnavailable):
    """A care partner must confirm the person to follow."""


class CarelinkLinkUnavailable(CarelinkUnavailable):
    """A unique active link could not be verified."""


def patient_key(username: str) -> str:
    """Match the exact CareLink username without storing it in a new entry."""
    return hashlib.sha256(username.encode()).hexdigest()


def active_links(patients) -> dict[str, str]:
    """Return selectable links, rejecting ambiguous or incomplete active lists."""
    if not isinstance(patients, list):
        raise CarelinkUnavailable
    links = {}
    for patient in patients:
        if not isinstance(patient, dict) or not isinstance(patient.get("status"), str):
            raise CarelinkUnavailable
        if patient["status"] != "ACTIVE":
            continue
        username = patient.get("username")
        if not isinstance(username, str) or not username.strip():
            raise CarelinkUnavailable
        key = patient_key(username)
        if key in links:
            raise CarelinkLinkUnavailable
        links[key] = username
    return links


class CarelinkClient:
    """Carelink Client library"""

    def __init__(
        self,
        carelink_refresh_token,
        carelink_token,
        client_id,
        client_secret,
        mag_identifier,
        carelink_patient_id,
        config_path=None,
        entry_id=None,
        selected_key=None,
    ):

        # Auth info
        self.__carelink_refresh_token = carelink_refresh_token
        self.__carelink_access_token = carelink_token
        self.__client_id = client_id
        self.__client_secret = client_secret
        self.__mag_identifier = mag_identifier
        self.__token_data = None
        self.login_source = None
        self.__validation_only = False
        self.__checking_shared = False
        self.__rejected_shared_mtime = None
        # helper token data
        self.__auth_token_validto = None
        self.__renewal_after: datetime | None = None
        self.__refresh_attempted = False
        self.__token_rejected = False

        # Session info
        # Older forms let direct accounts enter their own username here.
        self.__legacy_patient_id = carelink_patient_id if selected_key is None else None
        self.__selected_key = (
            patient_key(carelink_patient_id) if carelink_patient_id else selected_key
        )
        self.pending_links = {}
        self.__carelink_patient_id = None

        # Config path for storing auth file (unique per entry_id to support multiple instances)
        if entry_id:
            auth_filename = f"{AUTH_FILE_PREFIX}_{entry_id}.json"
        else:
            auth_filename = f"{AUTH_FILE_PREFIX}.json"

        if config_path:
            self.__auth_file_path = os.path.join(config_path, auth_filename)
            self.__legacy_auth_file_path = os.path.join(config_path, LEGACY_AUTH_FILE)
            self.__shared_auth_file_path = os.path.join(config_path, SHARED_AUTH_FILE)
        else:
            self.__auth_file_path = auth_filename
            self.__legacy_auth_file_path = LEGACY_AUTH_FILE
            self.__shared_auth_file_path = SHARED_AUTH_FILE
        self.__session_role = None
        self.__session_username = None
        self.__session_config = None
        self.__session_country = None

        # State info
        self.__initialized = False

        self._async_client = None

        self.__common_headers = {
            # Common browser headers
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 10; Nexus 5X Build/QQ3A.200805.001)",
        }

    def use_login_data(self, data):
        """Validate one candidate without reading or writing any credential files."""
        self.__token_data = login_fields(data)
        self.__validation_only = True

    @property
    def login_data(self):
        """Return the validated candidate, including any token rotation."""
        return login_fields(self.__token_data)

    async def async_client(self):
        """Return the httpx client."""
        if not self._async_client:
            self._async_client = await asyncio.to_thread(httpx.AsyncClient)
        return self._async_client

    async def close(self):
        """Close the HTTP client."""
        if self._async_client:
            await self._async_client.aclose()
            self._async_client = None

    @staticmethod
    async def _request(request):
        """Pass service backoff to the caller without retaining a response."""
        try:
            response = await request
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise CarelinkUnavailable(unreachable=True) from None
        if response.status_code in (429, 503):
            raise CarelinkUnavailable(
                retry_after=retry_delay(
                    response.headers.get("Retry-After"), datetime.now(tz=UTC)
                )
            )
        return response

    async def fetch_async(self, url, headers, params=None):
        """Keep discovery anonymous even when it redirects to another region."""
        client = await self.async_client()
        if not {"authorization", "mag-identifier"}.intersection(
            key.lower() for key in headers
        ):
            return await self._request(
                client.get(
                    url,
                    headers=headers,
                    params=params,
                    follow_redirects=True,
                    timeout=30,
                )
            )
        return await self._request(
            same_origin_request(client, "GET", url, headers, params)
        )

    async def post_async(self, url, headers, data=None, params=None):
        """Send form or JSON data and limit redirects to the original destination."""
        client = await self.async_client()
        body = {"content": data} if isinstance(data, str) else {"data": data}
        return await self._request(
            same_origin_request(client, "POST", url, headers, params, **body)
        )

    async def __get_data(self, path, query_params, request_body):
        printdbg("__get_data()")
        if path is None:
            url = self.__session_config["baseUrlCumulus"] + "/display/message"
        else:
            url = path
        if not await self.__handle_authorization_token():
            return None

        # Discovery and SSO must always use the original, anonymous headers.
        headers = self.__common_headers.copy()
        if "mag-identifier" in self.__token_data:
            headers["mag-identifier"] = self.__token_data["mag-identifier"]
        headers["Authorization"] = "Bearer " + self.__token_data["access_token"]
        try:
            if request_body is None:
                headers["Accept"] = "application/json, text/plain, */*"
                headers["Content-Type"] = "application/json; charset=utf-8"
                response = await self.fetch_async(
                    url, headers=headers, params=query_params
                )
            else:
                headers["Accept"] = (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,"
                    "image/avif,image/webp,image/apng,*/*;q=0.8,"
                    "application/signed-exchange;v=b3;q=0.9"
                )
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                response = await self.post_async(
                    url, headers=headers, data=request_body
                )
            if response.status_code == 200:
                result = response.json()
                if result is None:
                    raise CarelinkUnavailable
                return result
            printdbg(f"CareLink request failed (HTTP {response.status_code})")
            # Renew at most once per poll. HA schedules the next attempt.
            if response.status_code not in AUTH_ERROR_CODES:
                raise CarelinkUnavailable
            self.__token_rejected = True
            if self.__refresh_attempted:
                raise CarelinkUnavailable(retry_after=self._renewal_delay())
            if not await self.__refresh_token(self.__session_config, self.__token_data):
                return None
            # These candidates have no saved renewal to retry on the next poll.
            # The refresh-attempt guard above bounds this to one extra request.
            if self.__validation_only or self.__checking_shared:
                return await self.__get_data(path, query_params, request_body)
        except (httpx.RequestError, ValueError) as error:
            printdbg(f"CareLink request failed: {type(error).__name__}")
        raise CarelinkUnavailable

    async def __check_links(self):
        """Only release readings for the saved person, even on a cached session."""
        self.__carelink_patient_id = None
        self.pending_links = {}
        patients = await self.__get_patients()
        if patients is None:
            return False
        links = active_links(patients)
        if not links:
            raise CarelinkLinkUnavailable
        if self.__selected_key is None:
            self.pending_links = links
        elif self.__selected_key in links:
            self.__carelink_patient_id = links[self.__selected_key]
        else:
            raise CarelinkLinkUnavailable
        return True

    async def __get_patients(self):
        printdbg("__get_patients()")
        url = self.__session_config["baseUrlCareLink"] + "/links/patients"
        return await self.__get_data(url, None, None)

    async def __get_my_user(self):
        printdbg("__get_my_user()")
        url = self.__session_config["baseUrlCareLink"] + "/users/me"
        return await self.__get_data(url, None, None)

    async def __get_config_settings(self):
        printdbg("__get_config_settings()")
        try:
            resp = await self.fetch_async(CARELINK_CONFIG_URL, self.__common_headers)
            if not resp.status_code == 200:
                raise ValueError(
                    f"__get_config_settings() CARELINK_CONFIG_URL response is not OK: {resp.status_code}"
                )
            data = resp.json()
            region = None
            config = None

            for c in data["supportedCountries"]:
                try:
                    region = c[self.__session_country.upper()]["region"]
                    break
                except KeyError:
                    pass
            if region is None:
                raise ValueError(
                    f"ERROR: country code {self.__session_country} is not supported"
                )
            printdbg(f"User region: {region}")

            for c in data["CP"]:
                if c["region"] == region:
                    config = c
                    break
            if config is None:
                raise ValueError(
                    f"ERROR: failed to get config base urls for region {region}"
                )

            sso_configuration_key = config["UseSSOConfiguration"]
            is_auth0 = "Auth0" in sso_configuration_key

            resp = await self.fetch_async(
                config[sso_configuration_key], self.__common_headers
            )
            if not resp.status_code == 200:
                raise ValueError(
                    f"__get_config_settings() SSOConfiguration response is not OK: {resp.status_code}"
                )
            sso_config = resp.json()

            # The MAG token generator reads nested OAuth endpoints. Auth0 and
            # older flat configurations expose them at the top level.
            oauth = sso_config if is_auth0 else sso_config.get("oauth", sso_config)
            endpoints = oauth["system_endpoints"]
            if is_auth0 and sso_config.get("issuer"):
                sso_base_url = sso_config["issuer"]
            elif "server" in sso_config:
                server = sso_config["server"]
                sso_base_url = (
                    f"https://{server['hostname']}:{server['port']}/{server['prefix']}"
                )
            elif is_auth0 and endpoints.get(
                "authorization_endpoint_path", ""
            ).startswith("https://"):
                sso_base_url = endpoints["authorization_endpoint_path"].rsplit("/", 1)[
                    0
                ]
            else:
                raise ValueError("Missing SSO base URL")

            token_url = sso_base_url.rstrip("/") + endpoints["token_endpoint_path"]
            if not config.get("baseUrlCareLink") or not config.get("baseUrlCumulus"):
                raise ValueError("Missing CareLink service URL")
            config["token_url"] = token_url
            return config
        except CarelinkUnavailable:
            raise
        except Exception as error:
            _LOGGER.debug(
                "Carelink API: configuration lookup failed",
                exc_info=redacted_exception(error),
            )
        raise CarelinkUnavailable

    # Periodic data from CareLink Cloud
    async def __get_connect_display_message(self, username, role, patient_id=None):
        printdbg("__get_connect_display_message()")

        # The Cumulus endpoint answers HTTP 206 "Upgrade application" without these fields in the body
        user_json = {
            "username": username,
            "role": role,
            "appVersion": CARELINK_APP_VERSION,
            "os": "android",
        }

        if patient_id:
            user_json["patientId"] = patient_id

        request_body = json.dumps(user_json)
        recent_data = await self.__get_data(None, None, request_body)
        return recent_data

    async def _get_access_token_payload(self, token_data):
        printdbg("_get_access_token_payload()")
        try:
            token = token_data["access_token"]
        except (KeyError, TypeError):
            printdbg("no access token found")
            return None
        try:
            # Decode json web token payload
            payload_b64 = token.split(".")[1]
            payload_b64_bytes = payload_b64.encode()
            missing_padding = (4 - len(payload_b64_bytes) % 4) % 4
            if missing_padding:
                payload_b64_bytes += b"=" * missing_padding
            payload_bytes = base64.urlsafe_b64decode(payload_b64_bytes)
            payload = payload_bytes.decode()
            payload_json = json.loads(payload)

            # A refreshed token must also work on the next login.
            details = payload_json["token_details"]
            for field in ("country", "preferred_username"):
                if not isinstance(details[field], str) or not details[field].strip():
                    raise ValueError("Missing token details")

            token_dt = datetime.fromtimestamp(payload_json["exp"], tz=UTC)
        except (
            AttributeError,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            OSError,
            OverflowError,
        ) as error:
            printdbg(f"Malformed access token: {type(error).__name__}")
            return None
        self.__auth_token_validto = token_dt
        return payload_json

    async def __execute_init_procedure(self, token_data, *, renew=False):
        printdbg("__execute_init_procedure()")
        if token_data != self.__token_data:
            self.__token_rejected = False
        self.__token_data = token_data
        payload = await self._get_access_token_payload(self.__token_data)
        if not payload:
            return False

        details = payload["token_details"]
        self.__session_country = details["country"]
        self.__session_config = await self.__get_config_settings()
        if renew and not await self.__refresh_token(self.__session_config, token_data):
            return False
        user = await self.__get_my_user()
        if user is None:
            return False
        if not isinstance(user, dict) or not user.get("role"):
            raise CarelinkUnavailable

        is_partner = user["role"] in ("CARE_PARTNER", "CARE_PARTNER_OUS")
        if is_partner:
            if not await self.__check_links():
                return False
        else:
            if user["role"] not in ("PATIENT", "PATIENT_OUS"):
                raise CarelinkUnavailable
            if (
                self.__selected_key is not None
                and self.__legacy_patient_id != details["preferred_username"]
            ):
                raise CarelinkLinkUnavailable
            self.__carelink_patient_id = None
        self.__session_role = "carepartner" if is_partner else "patient"
        self.__session_username = details["preferred_username"]
        return True

    async def _exchange_grant(self, url, headers, data):
        """Share a simultaneous request only when every credential matches."""
        key = (
            asyncio.get_running_loop(),
            url,
            tuple(headers.items()),
            tuple(data.items()),
        )
        if (task := _refreshes.get(key)) is None:
            task = asyncio.create_task(
                self.post_async(url=url, headers=headers, data=data)
            )
            _refreshes[key] = task

            def done(completed):
                del _refreshes[key]
                if not completed.cancelled():
                    completed.exception()  # All waiting flows may have been cancelled.

            task.add_done_callback(done)
        return await asyncio.shield(task)

    def _renewal_delay(self) -> int | None:
        """Return the remaining wait for the token endpoint, without a timer."""
        if self.__renewal_after is None:
            return None
        delay = math.ceil((self.__renewal_after - datetime.now(tz=UTC)).total_seconds())
        if delay > 0:
            return min(delay, 86400)
        self.__renewal_after = None
        return None

    async def __refresh_token(self, config, token_data):
        printdbg("__refresh_token")
        self.__refresh_attempted = True
        if delay := self._renewal_delay():
            raise CarelinkUnavailable(retry_after=delay)
        token_url = config["token_url"]

        user_data = {
            "refresh_token": token_data["refresh_token"],
            "client_id": token_data["client_id"],
            "grant_type": "refresh_token",
        }
        if "client_secret" in token_data:
            user_data["client_secret"] = token_data["client_secret"]
        try:
            headers = {}
            if "mag-identifier" in token_data:
                headers["mag-identifier"] = token_data["mag-identifier"]
            try:
                response = await self._exchange_grant(token_url, headers, user_data)
            except CarelinkUnavailable as error:
                if error.retry_after is not None:
                    self.__renewal_after = datetime.now(tz=UTC) + timedelta(
                        seconds=error.retry_after
                    )
                raise
            if response.status_code == 200:
                response_data = response.json()
                updated = {
                    **token_data,
                    "access_token": response_data["access_token"],
                    "refresh_token": response_data["refresh_token"],
                }
                if (
                    not isinstance(updated["refresh_token"], str)
                    or not updated["refresh_token"].strip()
                ):
                    raise CarelinkUnavailable
                if not await self._same_account(token_data, updated):
                    raise CarelinkUnavailable
                if self.__auth_token_validto <= datetime.now(tz=UTC):
                    raise CarelinkUnavailable
                self.__token_data = updated
                self.__token_rejected = False
                if not self.__validation_only and not self.__checking_shared:
                    await self._write_token_file(updated, self.__auth_file_path)
                return True
            printdbg(f"Token refresh failed (HTTP {response.status_code})")
            if _invalid_grant(response):
                raise CarelinkAuthRejected
            if response.status_code in (400, *AUTH_ERROR_CODES):
                return False
        except (
            httpx.RequestError,
            ValueError,
            KeyError,
            TypeError,
            RecursionError,
        ) as error:
            printdbg(f"Token refresh failed: {type(error).__name__}")
        raise CarelinkUnavailable

    async def __handle_authorization_token(self):
        """Allow early renewal to fail while the current token is still usable."""
        if not await self._get_access_token_payload(self.__token_data):
            return False
        expires_at = self.__auth_token_validto
        if (
            not self.__token_rejected
            and expires_at - datetime.now(tz=UTC) >= TOKEN_RENEWAL_WINDOW
        ):
            return True

        if not self.__refresh_attempted:
            try:
                if await self.__refresh_token(self.__session_config, self.__token_data):
                    return True
                if self.__validation_only or self.__checking_shared:
                    return False
            except CarelinkUnavailable:
                if self.__token_rejected or expires_at <= datetime.now(tz=UTC):
                    raise
                printdbg("Token renewal temporarily unavailable")

        # Time can cross the expiry boundary while awaiting the renewal request.
        if self.__token_rejected or expires_at <= datetime.now(tz=UTC):
            raise CarelinkUnavailable(retry_after=self._renewal_delay())
        return True

    @property
    def is_direct_account(self) -> bool:
        """A direct account cannot add linked people."""
        return self.__session_role == "patient"

    async def available_links(self):
        """Read the current links for a care partner's settings form."""
        if self.__session_role == "carepartner":
            self.__refresh_attempted = False
            return active_links(await self.__get_patients())
        if not await self.login():
            raise CarelinkUnavailable
        links, self.pending_links = self.pending_links, {}
        return links

    async def get_recent_data(self, *, selected_key=None):
        """Bind a display request and its response check to the same person."""
        if not self.__initialized:
            return None
        try:
            patient = self.__carelink_patient_id
            if selected_key is not None:
                # A multi-person client has no default, even with one active link.
                patient = self.pending_links.get(selected_key)
                if not patient:
                    raise CarelinkLinkUnavailable
            elif self.__session_role == "carepartner" and not patient:
                raise CarelinkSelectionRequired
            response = await self.__get_connect_display_message(
                self.__session_username, self.__session_role, patient
            )
            # Some responses echo the requested identity, others omit it.
            expected = patient or self.__session_username
            if isinstance(response, dict):
                for part in (response, response.get("patientData")):
                    if not isinstance(part, dict):
                        continue
                    for field in ("patientId", "patientUsername"):
                        if field in part and part[field] != expected:
                            if self.__session_role == "carepartner":
                                raise CarelinkLinkUnavailable
                            raise CarelinkUnavailable
            return response
        finally:
            if selected_key is not None:
                self.pending_links = {}
            self.__refresh_attempted = False

    async def _write_token_file(self, obj, filename):
        try:
            await asyncio.to_thread(save_login_data, filename, obj)
            return True
        except OSError as error:
            _LOGGER.warning(
                "Failed to save CareLink login data", exc_info=redacted_exception(error)
            )
            return False

    async def _same_account(self, current, candidate):
        """Match account and country before accepting replacement credentials."""
        old = await self._get_access_token_payload(current)
        new = await self._get_access_token_payload(candidate)
        if old is None or new is None:
            return False
        previous = old["token_details"]
        replacement = new["token_details"]
        return (
            previous["preferred_username"] == replacement["preferred_username"]
            and previous["country"].upper() == replacement["country"].upper()
        )

    async def _load_shared_seed_if_newer(self, filename, current):
        if self.login_source not in (None, "shared") or not current:
            return None
        try:
            shared_mtime = await asyncio.to_thread(
                os.path.getmtime, self.__shared_auth_file_path
            )
            entry_mtime = await asyncio.to_thread(os.path.getmtime, filename)
            if (
                shared_mtime <= entry_mtime
                or shared_mtime == self.__rejected_shared_mtime
            ):
                return None
            seed = await asyncio.to_thread(
                read_login_file, self.__shared_auth_file_path
            )
        except FileNotFoundError:
            return None
        except (OSError, TypeError, ValueError, RecursionError):
            printdbg("Unable to read the shared login file")
            return None
        if await self._same_account(current, seed):
            return shared_mtime, seed
        return None

    async def _process_token_file(self, filename):
        """Only legacy entries can fall back to a file they did not select."""
        try:
            return await asyncio.to_thread(read_login_file, filename)
        except FileNotFoundError:
            if self.login_source is not None:
                return None
        except (OSError, TypeError, ValueError, RecursionError):
            printdbg("Unable to read CareLink login data")
            return None

        # Older entries can have manual fields and a file. Never let obsolete
        # form values override a working private file or switch accounts.
        try:
            static = login_fields(
                {
                    "access_token": self.__carelink_access_token,
                    "refresh_token": self.__carelink_refresh_token,
                    "client_id": self.__client_id,
                    "client_secret": self.__client_secret,
                    "mag-identifier": self.__mag_identifier,
                }
            )
        except ValueError:
            static = None
        for path in (self.__shared_auth_file_path, self.__legacy_auth_file_path):
            if path == filename:
                continue
            try:
                credentials = await asyncio.to_thread(read_login_file, path)
            except FileNotFoundError:
                continue
            except (OSError, TypeError, ValueError, RecursionError):
                printdbg("Unable to read fallback CareLink login data")
                continue
            if static and not await self._same_account(static, credentials):
                continue
            await self._write_token_file(credentials, filename)
            return credentials

        if static:
            await self._write_token_file(static, filename)
        return static

    async def matches_saved_account(self):
        """Compare an isolated candidate with this entry's private login only."""
        try:
            saved = await asyncio.to_thread(read_login_file, self.__auth_file_path)
        except (OSError, ValueError, TypeError, RecursionError):
            return False
        return await self._same_account(saved, self.__token_data)

    async def login(self, *, renew=False):
        """Check the session, optionally verifying a replacement's refresh grant."""
        self.__refresh_attempted = False
        if self.__validation_only:
            self.__initialized = False
            self.__initialized = await self.__execute_init_procedure(
                self.__token_data, renew=renew
            )
            return self.__initialized

        current = self.__token_data
        if not self.__initialized:
            current = await self._process_token_file(self.__auth_file_path)
        shared = await self._load_shared_seed_if_newer(self.__auth_file_path, current)
        if shared is not None:
            shared_mtime, seed = shared
            # Keep the working file intact until the new session is accepted.
            self.__initialized = False
            self.__checking_shared = True
            try:
                if not await self.__execute_init_procedure(seed):
                    return False
                if not await self._write_token_file(
                    self.__token_data, self.__auth_file_path
                ):
                    raise CarelinkUnavailable
                self.__initialized = True
            except CarelinkAuthRejected:
                # Even the same refresh token can fail under a different client ID.
                grant_fields = (
                    "refresh_token",
                    "client_id",
                    "client_secret",
                    "mag-identifier",
                )
                if all(seed.get(k) == current.get(k) for k in grant_fields):
                    raise
                # Ignore this version of the rejected import and check the
                # entry's own grant independently.
                self.__rejected_shared_mtime = shared_mtime
                self.__checking_shared = False
                self.__refresh_attempted = False
                self.__initialized = await self.__execute_init_procedure(current)
            finally:
                self.__checking_shared = False
        elif not self.__initialized:
            self.__initialized = await self.__execute_init_procedure(current)
        elif self.__session_role == "carepartner":
            self.__initialized = False
            self.__initialized = await self.__check_links()
        return self.__initialized

    def run_in_console(self):
        """If running this module directly, print all the values in the console."""

        async def read():
            try:
                if await self.login():
                    print(f"data: {await self.get_recent_data()}")
            except CarelinkAuthRejected:
                print("Generate new CareLink login data.")
            except CarelinkSelectionRequired:
                print("Specify the linked CareLink username with --patientId.")
            except CarelinkUnavailable:
                print("CareLink is unavailable. Try again later.")
            finally:
                await self.close()

        print("Reading...")
        asyncio.run(read())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Retrieve recent data from last 24h from Medtronic Carelink."
    )
    parser.add_argument(
        "-i", "--patientId", dest="carelink_patient", help="Carelink Patient ID"
    )
    parser.add_argument("-t", "--token", dest="token", help="Carelink Token")
    parser.add_argument("-r", "--rtoken", dest="refresh_token", help="Refresh Token")
    parser.add_argument("-c", "--clientid", dest="client_id", help="Client ID")
    parser.add_argument("-s", "--secret", dest="client_secret", help="Client Secret")
    parser.add_argument("-m", "--mag", dest="mag_identifier", help="Mag Identifier")
    args = parser.parse_args()

    TESTAPI = CarelinkClient(
        carelink_token=args.token,
        carelink_patient_id=args.carelink_patient,
        carelink_refresh_token=args.refresh_token,
        client_id=args.client_id,
        client_secret=args.client_secret,
        mag_identifier=args.mag_identifier,
    )

    TESTAPI.run_in_console()
