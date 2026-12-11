
import pytest

from django.contrib.auth import authenticate, get_user_model
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone


User = get_user_model()

pytestmark = pytest.mark.django_db

PASSWORD = "APIWatch-Test-Password-2026!"


def test_create_user():
    user = User.objects.create_user(
        email="Alice@Example.com",
        password=PASSWORD,
    )

    assert user.pk is not None
    assert user.email == "alice@example.com"
    assert user.is_active is True
    assert user.is_staff is False
    assert user.is_superuser is False
    assert timezone.is_aware(user.created_at)


def test_password_is_hashed():
    user = User.objects.create_user(
        email="alice@example.com",
        password=PASSWORD,
    )

    user.refresh_from_db()

    assert user.password != PASSWORD
    assert user.check_password(PASSWORD)
    assert not user.check_password("incorrect-password")


@pytest.mark.parametrize("email", ["", None, "invalid-email"])
def test_invalid_email_is_rejected(email):
    with pytest.raises(ValueError):
        User.objects.create_user(
            email=email,
            password=PASSWORD,
        )


def test_duplicate_email_is_rejected():
    User.objects.create_user(
        email="alice@example.com",
        password=PASSWORD,
    )

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            User.objects.create_user(
                email="alice@example.com",
                password=PASSWORD,
            )


def test_case_insensitive_email_database_constraint():
    User.objects.create_user(
        email="alice@example.com",
        password=PASSWORD,
    )

    # bulk_create bypasses User.save() and the custom manager.
    # The database itself must still reject the duplicate.
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            User.objects.bulk_create([
                User(
                    email="ALICE@example.com",
                    password="!",
                ),
            ])


def test_create_superuser():
    user = User.objects.create_superuser(
        email="admin@example.com",
        password=PASSWORD,
    )

    assert user.is_staff is True
    assert user.is_superuser is True
    assert user.is_active is True
    assert user.check_password(PASSWORD)


@pytest.mark.parametrize(
    "field",
    ["is_staff", "is_superuser", "is_active"],
)
def test_superuser_requires_correct_flags(field):
    with pytest.raises(ValueError):
        User.objects.create_superuser(
            email="admin@example.com",
            password=PASSWORD,
            **{field: False},
        )


def test_superuser_requires_password():
    with pytest.raises(ValueError):
        User.objects.create_superuser(
            email="admin@example.com",
            password=None,
        )


def test_authentication_with_email():
    user = User.objects.create_user(
        email="alice@example.com",
        password=PASSWORD,
    )

    authenticated_user = authenticate(
        email="ALICE@EXAMPLE.COM",
        password=PASSWORD,
    )

    assert authenticated_user == user


def test_wrong_password_rejected():
    User.objects.create_user(
        email="alice@example.com",
        password=PASSWORD,
    )

    assert authenticate(
        email="alice@example.com",
        password="wrong-password",
    ) is None


def test_inactive_user_cannot_authenticate():
    User.objects.create_user(
        email="alice@example.com",
        password=PASSWORD,
        is_active=False,
    )

    assert authenticate(
        email="alice@example.com",
        password=PASSWORD,
    ) is None


def test_admin_user_creation_page(client):
    admin = User.objects.create_superuser(
        email="admin@example.com",
        password=PASSWORD,
    )

    client.force_login(admin)

    response = client.get(
        reverse("admin:accounts_user_add")
    )

    assert response.status_code == 200
    assert "email" in response.context["adminform"].form.fields


def test_admin_can_create_user(client):
    admin = User.objects.create_superuser(
        email="admin@example.com",
        password=PASSWORD,
    )

    client.force_login(admin)

    response = client.post(
        reverse("admin:accounts_user_add"),
        {
            "email": "new-user@example.com",
            "password1": PASSWORD,
            "password2": PASSWORD,
            "_save": "Save",
        },
    )

    assert response.status_code == 302

    user = User.objects.get(email="new-user@example.com")

    assert user.check_password(PASSWORD)
    assert user.is_staff is False
    assert user.is_superuser is False
