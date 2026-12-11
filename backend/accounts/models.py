
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from .managers import UserManager


class User(AbstractBaseUser, PermissionsMixin):
    id = models.BigAutoField(primary_key=True)

    email = models.EmailField(
        max_length=254,
        unique=True,
    )

    password = models.CharField(
        max_length=255,
        db_column="password_hash",
    )

    is_active = models.BooleanField(
        default=True,
        db_default=True,
    )

    is_staff = models.BooleanField(default=False)

    created_at = models.DateTimeField(
        default=timezone.now,
        db_default=models.functions.Now(),
        editable=False,
    )

    objects = UserManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        db_table = "users"

        constraints = [
            models.UniqueConstraint(
                Lower("email"),
                name="uq_users_email_ci",
            ),
        ]

    def clean(self):
        super().clean()
        self.email = self.__class__.objects.normalize_email(self.email)

    def save(self, *args, **kwargs):
        self.email = self.__class__.objects.normalize_email(self.email)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.email
