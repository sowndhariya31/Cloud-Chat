from django.contrib import admin
from .models import UserContact, VerificationOTP


@admin.register(UserContact)
class UserContactAdmin(admin.ModelAdmin):
    list_display = ('user', 'email', 'email_verified', 'phone', 'phone_verified', 'updated_at')
    search_fields = ('user__username', 'email', 'phone')


@admin.register(VerificationOTP)
class VerificationOTPAdmin(admin.ModelAdmin):
    list_display = ('purpose', 'channel', 'target', 'is_verified', 'is_used', 'attempts', 'expires_at', 'created_at')
    list_filter = ('purpose', 'channel', 'is_verified', 'is_used')
    search_fields = ('target',)
