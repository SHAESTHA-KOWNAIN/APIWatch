
import pytest

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from rest_framework.test import APIClient


User = get_user_model()

pytestmark = pytest.mark.django_db

EMAIL = "alice@example.com"
PASSWORD = "APIWatch-Test-Password-2026!"

CSRF_URL = "/api/auth/csrf"
REGISTER_URL = "/api/auth/register"
LOGIN_URL = "/api/auth/login"
LOGOUT_URL = "/api/auth/logout"
ME_URL = "/api/auth/me"


@pytest.fixture
def api_client():
    return APIClient(enforce_csrf_checks=True)


@pytest.fixture
def user():
    return User.objects.create_user(
        email=EMAIL,
        password=PASSWORD,
    )


def get_csrf(client):
    response = client.get(CSRF_URL)

    assert response.status_code == 200

    return response.json()["csrfToken"]


def post_with_csrf(client, url, data, token=None):
    if token is None:
        token = get_csrf(client)

    return client.post(
        url,
        data,
        format="json",
        HTTP_X_CSRFTOKEN=token,
    )


def login_user(client, email=EMAIL, password=PASSWORD):
    return post_with_csrf(
        client,
        LOGIN_URL,
        {
            "email": email,
            "password": password,
        },
    )


# CSRF bootstrap


def test_csrf_bootstrap(api_client):
    response = api_client.get(CSRF_URL)

    assert response.status_code == 200
    assert response.json()["csrfToken"]
    assert "csrftoken" in response.cookies
    assert response.cookies["csrftoken"]["httponly"]
    assert response.cookies["csrftoken"]["samesite"] == "Lax"
    assert "no-store" in response["Cache-Control"]


# Registration


def test_register_user(api_client):
    response = post_with_csrf(
        api_client,
        REGISTER_URL,
        {
            "email": "Alice@Example.com",
            "password": PASSWORD,
        },
    )

    assert response.status_code == 201

    data = response.json()

    assert data["email"] == EMAIL
    assert set(data) == {"id", "email", "created_at"}

    user = User.objects.get(email=EMAIL)

    assert user.check_password(PASSWORD)
    assert user.password != PASSWORD
    assert user.is_staff is False
    assert user.is_superuser is False


def test_registration_does_not_create_session(api_client):
    response = post_with_csrf(
        api_client,
        REGISTER_URL,
        {
            "email": EMAIL,
            "password": PASSWORD,
        },
    )

    assert response.status_code == 201
    assert api_client.get(ME_URL).status_code == 403


@pytest.mark.parametrize(
    "email",
    ["", "invalid-email", "alice"],
)
def test_register_invalid_email(api_client, email):
    response = post_with_csrf(
        api_client,
        REGISTER_URL,
        {
            "email": email,
            "password": PASSWORD,
        },
    )

    assert response.status_code == 400
    assert "email" in response.json()
    assert User.objects.count() == 0


@pytest.mark.parametrize(
    "password",
    ["123", "123456789", "password"],
)
def test_register_weak_password(api_client, password):
    response = post_with_csrf(
        api_client,
        REGISTER_URL,
        {
            "email": EMAIL,
            "password": password,
        },
    )

    assert response.status_code == 400
    assert "password" in response.json()
    assert User.objects.count() == 0


def test_register_missing_password(api_client):
    response = post_with_csrf(
        api_client,
        REGISTER_URL,
        {"email": EMAIL},
    )

    assert response.status_code == 400
    assert "password" in response.json()


def test_register_duplicate_email(api_client, user):
    response = post_with_csrf(
        api_client,
        REGISTER_URL,
        {
            "email": EMAIL,
            "password": PASSWORD,
        },
    )

    assert response.status_code == 400
    assert User.objects.count() == 1


def test_register_case_insensitive_duplicate(api_client, user):
    response = post_with_csrf(
        api_client,
        REGISTER_URL,
        {
            "email": "ALICE@EXAMPLE.COM",
            "password": PASSWORD,
        },
    )

    assert response.status_code == 400
    assert User.objects.count() == 1


def test_registration_cannot_grant_admin_privileges(api_client):
    response = post_with_csrf(
        api_client,
        REGISTER_URL,
        {
            "email": EMAIL,
            "password": PASSWORD,
            "is_staff": True,
            "is_superuser": True,
        },
    )

    assert response.status_code == 201

    user = User.objects.get(email=EMAIL)

    assert user.is_staff is False
    assert user.is_superuser is False


# Login


def test_login_success(api_client, user):
    response = login_user(api_client)

    assert response.status_code == 200

    data = response.json()

    assert data["user"]["email"] == EMAIL
    assert "password" not in data["user"]
    assert data["csrfToken"]
    assert "sessionid" in response.cookies

    session_key = api_client.cookies["sessionid"].value

    assert Session.objects.filter(
        session_key=session_key,
    ).exists()


def test_login_case_insensitive_email(api_client, user):
    response = login_user(
        api_client,
        email="ALICE@EXAMPLE.COM",
    )

    assert response.status_code == 200


def test_login_wrong_password(api_client, user):
    response = login_user(
        api_client,
        password="wrong-password",
    )

    assert response.status_code == 400
    assert response.json() == {
        "detail": "Invalid email or password.",
    }

    assert api_client.get(ME_URL).status_code == 403


def test_login_unknown_email(api_client):
    response = login_user(api_client)

    assert response.status_code == 400
    assert response.json() == {
        "detail": "Invalid email or password.",
    }


def test_login_inactive_user(api_client, user):
    user.is_active = False
    user.save(update_fields=["is_active"])

    response = login_user(api_client)

    assert response.status_code == 400
    assert api_client.get(ME_URL).status_code == 403


def test_login_missing_password(api_client):
    response = post_with_csrf(
        api_client,
        LOGIN_URL,
        {"email": EMAIL},
    )

    assert response.status_code == 400
    assert "password" in response.json()


# Current authenticated user


def test_current_user_requires_authentication(api_client):
    response = api_client.get(ME_URL)

    assert response.status_code == 403


def test_current_user_authenticated(api_client, user):
    assert login_user(api_client).status_code == 200

    response = api_client.get(ME_URL)

    assert response.status_code == 200

    assert response.json()["id"] == user.pk
    assert response.json()["email"] == EMAIL

    assert set(response.json()) == {
        "id",
        "email",
        "created_at",
    }


def test_session_persists_across_requests(api_client, user):
    assert login_user(api_client).status_code == 200

    for _ in range(3):
        assert api_client.get(ME_URL).status_code == 200


# Logout


def test_logout_invalidates_session(api_client, user):
    login_response = login_user(api_client)

    assert login_response.status_code == 200

    session_key = api_client.cookies["sessionid"].value
    token = login_response.json()["csrfToken"]

    response = post_with_csrf(
        api_client,
        LOGOUT_URL,
        {},
        token=token,
    )

    assert response.status_code == 204
    assert response.content == b""

    assert not Session.objects.filter(
        session_key=session_key,
    ).exists()

    assert api_client.get(ME_URL).status_code == 403

    # Even replaying the old session cookie must fail.
    replay_client = APIClient()
    replay_client.cookies["sessionid"] = session_key

    assert replay_client.get(ME_URL).status_code == 403


def test_logout_requires_authentication(api_client):
    response = post_with_csrf(
        api_client,
        LOGOUT_URL,
        {},
    )

    assert response.status_code == 403


# CSRF security


@pytest.mark.parametrize(
    "url",
    [REGISTER_URL, LOGIN_URL],
)
def test_anonymous_unsafe_request_without_csrf_rejected(
    api_client,
    url,
):
    response = api_client.post(
        url,
        {
            "email": EMAIL,
            "password": PASSWORD,
        },
        format="json",
    )

    assert response.status_code == 403
    assert User.objects.count() == 0


@pytest.mark.parametrize(
    "url",
    [REGISTER_URL, LOGIN_URL],
)
def test_invalid_csrf_token_rejected(api_client, url):
    get_csrf(api_client)

    response = api_client.post(
        url,
        {
            "email": EMAIL,
            "password": PASSWORD,
        },
        format="json",
        HTTP_X_CSRFTOKEN="invalid-token",
    )

    assert response.status_code == 403


def test_csrf_cookie_without_header_rejected(api_client):
    get_csrf(api_client)

    response = api_client.post(
        REGISTER_URL,
        {
            "email": EMAIL,
            "password": PASSWORD,
        },
        format="json",
    )

    assert response.status_code == 403


def test_logout_without_csrf_rejected(api_client, user):
    assert login_user(api_client).status_code == 200

    response = api_client.post(
        LOGOUT_URL,
        {},
        format="json",
    )

    assert response.status_code == 403

    # The rejected request must not log the user out.
    assert api_client.get(ME_URL).status_code == 200


def test_csrf_rotates_after_login(api_client, user):
    old_token = get_csrf(api_client)
    old_cookie = api_client.cookies["csrftoken"].value

    response = post_with_csrf(
        api_client,
        LOGIN_URL,
        {
            "email": EMAIL,
            "password": PASSWORD,
        },
        token=old_token,
    )

    assert response.status_code == 200

    new_token = response.json()["csrfToken"]
    new_cookie = api_client.cookies["csrftoken"].value

    assert old_cookie != new_cookie

    old_token_response = post_with_csrf(
        api_client,
        LOGOUT_URL,
        {},
        token=old_token,
    )

    assert old_token_response.status_code == 403

    new_token_response = post_with_csrf(
        api_client,
        LOGOUT_URL,
        {},
        token=new_token,
    )

    assert new_token_response.status_code == 204


def test_cross_origin_registration_rejected(api_client):
    token = get_csrf(api_client)

    response = api_client.post(
        REGISTER_URL,
        {
            "email": EMAIL,
            "password": PASSWORD,
        },
        format="json",
        HTTP_X_CSRFTOKEN=token,
        HTTP_ORIGIN="https://untrusted.example",
    )

    assert response.status_code == 403
    assert User.objects.count() == 0


# Cookie security


def test_session_cookie_security(api_client, user):
    response = login_user(api_client)

    assert response.status_code == 200

    cookie = response.cookies["sessionid"]

    assert cookie["httponly"]
    assert cookie["samesite"] == "Lax"


def test_production_secure_cookie_flags(
    api_client,
    user,
    settings,
):
    settings.SESSION_COOKIE_SECURE = True
    settings.CSRF_COOKIE_SECURE = True

    csrf_response = api_client.get(
        CSRF_URL,
        secure=True,
    )

    assert csrf_response.status_code == 200
    assert csrf_response.cookies["csrftoken"]["secure"]

    token = csrf_response.json()["csrfToken"]

    response = api_client.post(
        LOGIN_URL,
        {
            "email": EMAIL,
            "password": PASSWORD,
        },
        format="json",
        secure=True,
        HTTP_X_CSRFTOKEN=token,
        HTTP_ORIGIN="https://testserver",
    )

    assert response.status_code == 200
    assert response.cookies["sessionid"]["secure"]
    assert response.cookies["sessionid"]["httponly"]
    assert response.cookies["csrftoken"]["secure"]


# HTTP method restrictions


@pytest.mark.parametrize(
    "url",
    [REGISTER_URL, LOGIN_URL],
)
def test_unsafe_endpoints_reject_get(api_client, url):
    response = api_client.get(url)

    assert response.status_code == 405


def test_logout_rejects_get(api_client, user):
    assert login_user(api_client).status_code == 200

    response = api_client.get(LOGOUT_URL)

    assert response.status_code == 405
    assert api_client.get(ME_URL).status_code == 200
