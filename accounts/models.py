from django.db import models
from django.contrib.auth.models import User


class UserContact(models.Model):
    """Stores unique verified email and phone contact details for a user."""

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='contact',
    )
    email = models.EmailField(
        max_length=254,
        unique=True,
        null=True,
        blank=True,
    )
    email_verified = models.BooleanField(default=False)
    phone = models.CharField(
        max_length=20,
        unique=True,
        null=True,
        blank=True,
    )
    phone_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Contact({self.user.username}: {self.email or '-'}, {self.phone or '-'})"


class VerificationOTP(models.Model):
    """Stores hashed one-time passcodes for registration and account recovery."""

    PURPOSE_CHOICES = [
        ('register', 'Register'),
        ('forgot', 'Forgot'),
    ]
    CHANNEL_CHOICES = [
        ('email', 'Email'),
        ('phone', 'Phone'),
    ]

    purpose = models.CharField(max_length=16, choices=PURPOSE_CHOICES)
    channel = models.CharField(max_length=10, choices=CHANNEL_CHOICES)
    target = models.CharField(max_length=254, db_index=True)
    code_hash = models.CharField(max_length=128)
    attempts = models.PositiveSmallIntegerField(default=0)
    is_verified = models.BooleanField(default=False)
    is_used = models.BooleanField(default=False)
    expires_at = models.DateTimeField()
    last_sent_at = models.DateTimeField(auto_now_add=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['purpose', 'channel', 'target']),
        ]
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"OTP({self.purpose}/{self.channel} -> {self.target})"
