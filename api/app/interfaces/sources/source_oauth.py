import base64
import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import NotRequired, TypedDict
from urllib.parse import urlencode, urlsplit

import httpx
from email_validator import EmailNotValidError, validate_email

from api.app import config
from api.app.config import now
from api.app.models.db.generated import Source
from api.app.models.db.session import provider_sessions
from api.app.models.db.sources import active_source
from api.app.models.errors import HubError
from api.app.services.security import seal, unseal

MAIL_ISSUER = "https://account.mail.ru"
MAIL_APP_REGISTRATION = "https://o2.mail.ru/app/"


def provider_json(
    label: str,
    operation: str,
    method: str,
    url: str,
    *,
    form: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    auth: tuple[str, str] | None = None,
) -> dict[str, object]:
    try:
        response = httpx.request(
            method,
            url,
            data=form,
            headers=headers,
            auth=auth,
            timeout=15,
            follow_redirects=False,
        )
    except httpx.RequestError:
        raise HubError(
            f"{label}: ошибка сети при операции «{operation}».", 502
        ) from None
    try:
        payload: object = response.json()
    except ValueError:
        payload = None
    if not response.is_success:
        detail = ""
        if isinstance(payload, dict):
            detail = {
                "invalid_client": " Проверьте регистрацию приложения Data Hub.",
                "invalid_grant": " Требуется повторное подключение ящика.",
                "invalid_scope": " Проверьте разрешения приложения у провайдера.",
            }.get(str(payload.get("error")), "")
        raise HubError(
            f"{label}: не удалось выполнить операцию «{operation}» (HTTP {response.status_code}).{detail}",
            502,
        )
    if not isinstance(payload, dict):
        raise HubError(f"{label}: некорректный ответ при операции «{operation}».", 502)
    return payload


@dataclass(frozen=True)
class OAuthEndpoints:
    authorize: str
    token: str
    profile: str
    revocation: str | None = None


def mailru_endpoints() -> OAuthEndpoints:
    metadata = provider_json(
        "Mail.ru",
        "настройки OAuth",
        "GET",
        MAIL_ISSUER + "/.well-known/openid-configuration",
    )
    if metadata.get("issuer") != MAIL_ISSUER:
        raise HubError("Mail.ru вернул настройки для другого сервера авторизации.", 502)

    def mail_endpoint(field: str) -> str:
        url = metadata.get(field)
        if isinstance(url, str):
            parsed = urlsplit(url)
            if (
                parsed.scheme == "https"
                and parsed.hostname
                and parsed.hostname.endswith(".mail.ru")
                and parsed.netloc == parsed.hostname
                and not parsed.query
                and not parsed.fragment
            ):
                return url
        raise HubError(f"Mail.ru вернул некорректный адрес {field}.", 502)

    return OAuthEndpoints(
        mail_endpoint("authorization_endpoint"),
        mail_endpoint("token_endpoint"),
        mail_endpoint("userinfo_endpoint"),
        mail_endpoint("revocation_endpoint"),
    )


class MailboxTokens(TypedDict):
    access_token: str
    expires_at: int
    refresh_token: NotRequired[str]
    scope: NotRequired[str]


@dataclass(frozen=True)
class MailOAuth:
    provider: str
    label: str
    scope: str
    endpoints: OAuthEndpoints | Callable[[], OAuthEndpoints]
    address_field: str
    required_scope: str = ""
    prompt: str = ""
    offline: bool = False
    basic_auth: bool = False
    profile_scheme: str = "Bearer"

    def urls(self) -> OAuthEndpoints:
        return self.endpoints() if callable(self.endpoints) else self.endpoints

    def credentials(self) -> tuple[str, str] | None:
        client = os.getenv(f"{self.provider.upper()}_CLIENT_ID")
        secret = os.getenv(f"{self.provider.upper()}_CLIENT_SECRET")
        return (client, secret) if client and secret else None

    def registration(self) -> tuple[str, str]:
        credentials = self.credentials()
        if credentials is None:
            raise HubError(
                f"Администратору нужно настроить OAuth для {self.label}.", 503
            )
        return credentials

    def callback_url(self) -> str:
        return f"{config.PUBLIC_URL}/connect/{self.provider}/callback"

    def authorize(self, state: str, verifier: str) -> str:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        params = {
            "client_id": self.registration()[0],
            "response_type": "code",
            "state": state,
            "redirect_uri": self.callback_url(),
            "scope": self.scope,
            "code_challenge": challenge.rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
        if self.prompt:
            params["prompt"] = self.prompt
        if self.offline:
            params["access_type"] = "offline"
        return self.urls().authorize + "?" + urlencode(params)

    def exchange(self, url: str, form: dict[str, str]) -> MailboxTokens:
        client, secret = self.registration()
        auth = None
        if self.basic_auth:
            auth = (client, secret)
            if form["grant_type"] == "refresh_token":
                form["client_id"] = client
        else:
            form.update(client_id=client, client_secret=secret)
        payload = provider_json(
            self.label, "получение токена", "POST", url, form=form, auth=auth
        )
        scope = payload.get("scope")
        if (
            self.required_scope
            and scope is not None
            and (not isinstance(scope, str) or self.required_scope not in scope.split())
        ):
            raise HubError(
                f"{self.label} не предоставил разрешение {self.required_scope}.", 403
            )
        access = payload.get("access_token")
        if not isinstance(access, str) or not access:
            raise HubError(f"{self.label} не вернул токен доступа.", 502)
        try:
            lifetime = int(str(payload.get("expires_in", 3600)))
        except ValueError:
            lifetime = 0
        if lifetime <= 0:
            raise HubError(f"{self.label} вернул недействительный срок токена.", 502)
        tokens: MailboxTokens = {
            "access_token": access,
            "expires_at": int(now().timestamp()) + lifetime,
        }
        if isinstance(scope, str):
            tokens["scope"] = scope
        refresh = payload.get("refresh_token")
        if isinstance(refresh, str) and refresh:
            tokens["refresh_token"] = refresh
        return tokens

    def complete(self, code: str, verifier: str) -> tuple[str, MailboxTokens]:
        urls = self.urls()
        tokens = self.exchange(
            urls.token,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.callback_url(),
                "code_verifier": verifier,
            },
        )
        if not tokens.get("refresh_token"):
            raise HubError(f"{self.label} не предоставил доступ для фоновой работы.")
        profile = provider_json(
            self.label,
            "получение адреса ящика",
            self.profile_method,
            urls.profile,
            headers={
                "Authorization": f"{self.profile_scheme} {tokens['access_token']}"
            },
        )
        self.verify_profile(profile)
        address = profile.get(self.address_field)
        if not isinstance(address, str) or len(address) > 254:
            raise HubError(f"{self.label} не вернул адрес почтового ящика.", 502)
        try:
            validate_email(address, check_deliverability=False)
        except EmailNotValidError:
            raise HubError(
                f"{self.label} вернул некорректный адрес почтового ящика.", 502
            ) from None
        return address, tokens

    profile_method = "GET"

    def verify_profile(self, profile: dict[str, object]) -> None:
        """Providers may require an explicit identity verification claim."""

    def access_token(self, channel: Source) -> str:
        with provider_sessions() as db:
            secret = unseal(active_source(db, channel.id).credentials)
        if float(secret["expires_at"]) > now().timestamp() + 60:
            return str(secret["access_token"])
        with provider_sessions.begin() as db:
            current = active_source(db, channel.id, lock=True)
            secret = unseal(current.credentials)
            if float(secret["expires_at"]) <= now().timestamp() + 60:
                updated = self.exchange(
                    self.urls().token,
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": str(secret["refresh_token"]),
                    },
                )
                secret.update(updated)
                current.credentials = seal(secret)
            return str(secret["access_token"])

    def revoke(self, refresh: str) -> str:
        instruction = f"Завершите отзыв доступа в настройках {self.label}."
        try:
            url = self.urls().revocation
            if url is None:
                return instruction
            form = {"token": refresh}
            auth = None
            if self.basic_auth:
                auth = self.registration()
                form["token_type_hint"] = "refresh_token"
            response = httpx.post(
                url, data=form, auth=auth, follow_redirects=False, timeout=10
            )
        except (HubError, httpx.RequestError):
            return instruction
        return "" if response.is_success else instruction


class MailRuOAuth(MailOAuth):
    profile_method = "POST"

    def verify_profile(self, profile: dict[str, object]) -> None:
        if profile.get("email_verified") is not True:
            raise HubError("Mail.ru не подтвердил адрес почтового ящика.", 403)
