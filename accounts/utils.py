import hashlib
import hmac
import json
import re
import secrets

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.core.validators import validate_email


OTP_EXPIRY_SECONDS = 300        # 5 minutes
OTP_RESEND_COOLDOWN = 60        # 60 seconds
OTP_MAX_ATTEMPTS = 5            # max wrong guesses per OTP
OTP_MAX_SENDS_PER_HOUR = 5      # rate limit per contact
TOKEN_MAX_AGE_SECONDS = 900     # 15 minutes to finish form after verify

_signer = TimestampSigner(salt='linkchat-otp-verify')


def normalize_email(raw):
    email = (raw or '').strip().lower()
    if not email:
        return ''
    try:
        validate_email(email)
    except ValidationError:
        raise ValueError('Please enter a valid email address.')
    return email


def normalize_phone(raw):
    """Normalize phone numbers to E.164-like format (defaults 10-digit numbers to +91)."""
    text = (raw or '').strip()
    if not text:
        return ''
    cleaned = re.sub(r'[\s\-\(\)]+', '', text)
    if cleaned.startswith('00'):
        cleaned = '+' + cleaned[2:]
    if cleaned.startswith('+'):
        digits = cleaned[1:]
        if not digits.isdigit() or not (8 <= len(digits) <= 15):
            raise ValueError('Please enter a valid phone number with country code (e.g. +919876543210).')
        return '+' + digits
    if cleaned.isdigit():
        if len(cleaned) == 10:
            default_cc = getattr(settings, 'DEFAULT_PHONE_COUNTRY_CODE', '+91')
            return f'{default_cc}{cleaned}'
        if 11 <= len(cleaned) <= 15:
            return '+' + cleaned
    raise ValueError('Please enter a valid 10-digit mobile number or include country code (e.g. +919876543210).')


def generate_otp_code():
    return f'{secrets.randbelow(1000000):06d}'


def hash_otp(purpose, channel, target, code):
    payload = f'{purpose}:{channel}:{target}:{code}'.encode('utf-8')
    key = settings.SECRET_KEY.encode('utf-8')
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def verify_otp_hash(purpose, channel, target, code, expected_hash):
    actual = hash_otp(purpose, channel, target, code)
    return hmac.compare_digest(actual, expected_hash)


def make_verification_token(otp_id, purpose, channel, target):
    raw = json.dumps({'id': otp_id, 'p': purpose, 'c': channel, 't': target}, separators=(',', ':'))
    return _signer.sign(raw)


def read_verification_token(token, purpose, channel, target):
    if not token:
        return None
    try:
        raw = _signer.unsign(token, max_age=TOKEN_MAX_AGE_SECONDS)
        data = json.loads(raw)
    except (BadSignature, SignatureExpired, json.JSONDecodeError):
        return None
    if data.get('p') != purpose or data.get('c') != channel or data.get('t') != target:
        return None
    return data.get('id')


def is_email_configured():
    return bool(getattr(settings, 'EMAIL_HOST_USER', '') and getattr(settings, 'EMAIL_HOST_PASSWORD', ''))


def is_sms_configured():
    provider = getattr(settings, 'SMS_PROVIDER', 'console').strip().lower()
    return provider == 'console' and bool(settings.DEBUG)


def send_email_otp(email, code, purpose):
    if not is_email_configured():
        raise RuntimeError(
            'Email OTP is not configured yet. Please add EMAIL_HOST_USER and EMAIL_HOST_PASSWORD '
            'in your .env file (for Gmail, use a 16-character App Password).'
        )

    action = 'verify your new LinkChat account' if purpose == 'register' else 'recover your LinkChat account'
    subject = f'Your LinkChat OTP Code: {code}'
    message = (
        f'Hello,\n\n'
        f'Use the following 6-digit OTP to {action}:\n\n'
        f'    {code}\n\n'
        f'This code expires in 5 minutes. Do not share it with anyone.\n\n'
        f'— LinkChat'
    )
    send_mail(
        subject=subject,
        message=message,
        from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', settings.EMAIL_HOST_USER),
        recipient_list=[email],
        fail_silently=False,
    )


def send_sms_otp(phone, code, purpose):
    """Print mobile OTP only to the Django terminal (free Console mode)."""
    provider = getattr(settings, 'SMS_PROVIDER', 'console').strip().lower()
    if provider != 'console':
        raise RuntimeError(
            'Unsupported SMS_PROVIDER. Set SMS_PROVIDER=console for free Django terminal OTP mode.'
        )
    if not settings.DEBUG:
        raise RuntimeError(
            'Console Mobile OTP mode is only allowed when DEBUG=True.'
        )

    label = 'Registration' if purpose == 'register' else 'Account Recovery'
    expires_min = OTP_EXPIRY_SECONDS // 60
    print('', flush=True)
    print('=' * 52, flush=True)
    print('  LINKCHAT MOBILE OTP (CONSOLE MODE)', flush=True)
    print(f'  Purpose : {label}', flush=True)
    print(f'  Mobile  : {phone}', flush=True)
    print(f'  OTP     : {code}', flush=True)
    print(f'  Expires : {expires_min} minutes', flush=True)
    print('=' * 52, flush=True)
    print('', flush=True)


def mask_email(email):
    if not email or '@' not in email:
        return ''
    name, domain = email.split('@', 1)
    if len(name) <= 2:
        masked = name[0] + '*'
    else:
        masked = name[:2] + '*' * min(len(name) - 2, 5)
    return f'{masked}@{domain}'


def mask_phone(phone):
    if not phone:
        return ''
    if len(phone) <= 4:
        return '*' * len(phone)
    return '*' * (len(phone) - 4) + phone[-4:]
