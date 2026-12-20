import json
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from chat.models import UserProfile

from .models import UserContact, VerificationOTP
from .utils import (
    OTP_EXPIRY_SECONDS,
    OTP_MAX_ATTEMPTS,
    OTP_MAX_SENDS_PER_HOUR,
    OTP_RESEND_COOLDOWN,
    TOKEN_MAX_AGE_SECONDS,
    generate_otp_code,
    hash_otp,
    is_email_configured,
    is_sms_configured,
    make_verification_token,
    mask_email,
    mask_phone,
    normalize_email,
    normalize_phone,
    read_verification_token,
    send_email_otp,
    send_sms_otp,
    verify_otp_hash,
)


def _parse_json(request):
    try:
        return json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return {}


def _find_user_by_contact(channel, target):
    """Return the User owning an email or phone (checks UserContact and legacy User.email)."""
    if channel == 'email':
        contact = UserContact.objects.filter(email__iexact=target).select_related('user').first()
        if contact:
            return contact.user
        return User.objects.filter(email__iexact=target).first()
    if channel == 'phone':
        contact = UserContact.objects.filter(phone=target).select_related('user').first()
        if contact:
            return contact.user
    return None


def _get_contact_summary(user):
    contact = UserContact.objects.filter(user=user).first()
    email = (contact.email if contact and contact.email else user.email) or ''
    phone = (contact.phone if contact and contact.phone else '') or ''
    return {
        'username': user.username,
        'email_masked': mask_email(email),
        'phone_masked': mask_phone(phone),
    }


def _consume_verified_otp(token, purpose, channel, target):
    """Validate both the signed token and the DB VerificationOTP record. Returns OTP obj or None."""
    otp_id = read_verification_token(token, purpose, channel, target)
    if not otp_id:
        return None
    cutoff = timezone.now() - timedelta(seconds=TOKEN_MAX_AGE_SECONDS)
    return VerificationOTP.objects.filter(
        id=otp_id,
        purpose=purpose,
        channel=channel,
        target=target,
        is_verified=True,
        is_used=False,
        created_at__gte=cutoff,
    ).first()


@require_POST
def api_send_otp(request):
    data = _parse_json(request)
    purpose = (data.get('purpose') or '').strip().lower()
    channel = (data.get('channel') or '').strip().lower()
    raw_target = data.get('target') or ''

    if purpose not in ('register', 'forgot'):
        return JsonResponse({'ok': False, 'error': 'Invalid verification purpose.'}, status=400)
    if channel not in ('email', 'phone'):
        return JsonResponse({'ok': False, 'error': 'Invalid channel. Choose email or phone.'}, status=400)

    try:
        target = normalize_email(raw_target) if channel == 'email' else normalize_phone(raw_target)
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)

    if not target:
        label = 'email address' if channel == 'email' else 'mobile phone number'
        return JsonResponse({'ok': False, 'error': f'Please enter your {label}.'}, status=400)

    existing_user = _find_user_by_contact(channel, target)
    if purpose == 'register' and existing_user:
        label = 'email address' if channel == 'email' else 'mobile phone number'
        return JsonResponse(
            {'ok': False, 'error': f'This {label} is already registered. Please sign in or use a different one.'},
            status=409,
        )
    if purpose == 'forgot' and not existing_user:
        label = 'email address' if channel == 'email' else 'mobile phone number'
        return JsonResponse(
            {'ok': False, 'error': f'No LinkChat account found with that {label}.'},
            status=404,
        )

    now = timezone.now()

    # Cooldown check (60s per contact & purpose)
    latest = VerificationOTP.objects.filter(purpose=purpose, channel=channel, target=target).first()
    if latest:
        elapsed = (now - latest.last_sent_at).total_seconds()
        if elapsed < OTP_RESEND_COOLDOWN:
            wait = int(OTP_RESEND_COOLDOWN - elapsed) + 1
            return JsonResponse(
                {'ok': False, 'error': f'Please wait {wait} seconds before requesting another OTP.', 'cooldown': wait},
                status=429,
            )

    # Hourly send limit
    hour_ago = now - timedelta(hours=1)
    recent_count = VerificationOTP.objects.filter(
        purpose=purpose,
        channel=channel,
        target=target,
        created_at__gte=hour_ago,
    ).count()
    if recent_count >= OTP_MAX_SENDS_PER_HOUR:
        return JsonResponse(
            {'ok': False, 'error': 'Too many OTP requests. Please try again after some time.'},
            status=429,
        )

    code = generate_otp_code()
    try:
        if channel == 'email':
            send_email_otp(target, code, purpose)
        else:
            send_sms_otp(target, code, purpose)
    except RuntimeError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=503)
    except Exception:
        label = 'email' if channel == 'email' else 'SMS'
        return JsonResponse(
            {'ok': False, 'error': f'Could not send {label} OTP right now. Please check your provider settings and try again.'},
            status=502,
        )

    # Mark previous unused OTPs for this target as used so only the newest OTP works
    VerificationOTP.objects.filter(
        purpose=purpose,
        channel=channel,
        target=target,
        is_used=False,
    ).update(is_used=True)

    VerificationOTP.objects.create(
        purpose=purpose,
        channel=channel,
        target=target,
        code_hash=hash_otp(purpose, channel, target, code),
        expires_at=now + timedelta(seconds=OTP_EXPIRY_SECONDS),
        last_sent_at=now,
    )

    masked = mask_email(target) if channel == 'email' else mask_phone(target)
    if channel == 'email':
        response_msg = f'OTP sent to {masked}.'
    else:
        response_msg = f'OTP generated for {masked}. Check your Django terminal console.'
    return JsonResponse({
        'ok': True,
        'target': target,
        'masked': masked,
        'cooldown': OTP_RESEND_COOLDOWN,
        'expires_in': OTP_EXPIRY_SECONDS,
        'message': response_msg,
    })


@require_POST
def api_verify_otp(request):
    data = _parse_json(request)
    purpose = (data.get('purpose') or '').strip().lower()
    channel = (data.get('channel') or '').strip().lower()
    raw_target = data.get('target') or ''
    code = (data.get('code') or '').strip()

    if purpose not in ('register', 'forgot') or channel not in ('email', 'phone'):
        return JsonResponse({'ok': False, 'error': 'Invalid verification request.'}, status=400)

    try:
        target = normalize_email(raw_target) if channel == 'email' else normalize_phone(raw_target)
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)

    if not code.isdigit() or len(code) != 6:
        return JsonResponse({'ok': False, 'error': 'Please enter the 6-digit OTP code.'}, status=400)

    otp = VerificationOTP.objects.filter(
        purpose=purpose,
        channel=channel,
        target=target,
        is_used=False,
    ).first()

    if not otp:
        return JsonResponse({'ok': False, 'error': 'No active OTP found. Please request a new OTP.'}, status=400)

    if timezone.now() > otp.expires_at:
        otp.is_used = True
        otp.save(update_fields=['is_used'])
        return JsonResponse({'ok': False, 'error': 'This OTP has expired. Please request a new one.'}, status=400)

    if otp.attempts >= OTP_MAX_ATTEMPTS:
        otp.is_used = True
        otp.save(update_fields=['is_used'])
        return JsonResponse({'ok': False, 'error': 'Too many wrong attempts. Please request a new OTP.'}, status=429)

    if not verify_otp_hash(purpose, channel, target, code, otp.code_hash):
        otp.attempts += 1
        otp.save(update_fields=['attempts'])
        remaining = max(OTP_MAX_ATTEMPTS - otp.attempts, 0)
        if remaining == 0:
            otp.is_used = True
            otp.save(update_fields=['is_used'])
            return JsonResponse({'ok': False, 'error': 'Too many wrong attempts. Please request a new OTP.'}, status=429)
        return JsonResponse(
            {'ok': False, 'error': f'Invalid OTP. {remaining} attempt(s) remaining.'},
            status=400,
        )

    otp.is_verified = True
    otp.save(update_fields=['is_verified'])
    token = make_verification_token(otp.id, purpose, channel, target)

    payload = {
        'ok': True,
        'token': token,
        'target': target,
        'message': f'{channel.capitalize()} verified successfully!',
    }

    if purpose == 'forgot':
        user = _find_user_by_contact(channel, target)
        if not user:
            return JsonResponse({'ok': False, 'error': 'Account no longer exists.'}, status=404)
        payload.update(_get_contact_summary(user))

    return JsonResponse(payload)


def register(request):
    context = {
        'contact_method': 'email',
        'username': '',
        'email': '',
        'phone': '',
        'email_otp_token': '',
        'phone_otp_token': '',
        'email_verified': False,
        'phone_verified': False,
        'email_configured': is_email_configured(),
        'sms_configured': is_sms_configured(),
    }

    if request.method == 'POST':
        contact_method = (request.POST.get('contact_method') or 'email').strip().lower()
        if contact_method not in ('email', 'phone'):
            contact_method = 'email'

        username = (request.POST.get('username') or '').strip()
        raw_email = (request.POST.get('email') or '').strip() if contact_method == 'email' else ''
        raw_phone = (request.POST.get('phone') or '').strip() if contact_method == 'phone' else ''
        password = request.POST.get('password') or ''
        email_token = (request.POST.get('email_otp_token') or '').strip() if contact_method == 'email' else ''
        phone_token = (request.POST.get('phone_otp_token') or '').strip() if contact_method == 'phone' else ''

        context.update({
            'contact_method': contact_method,
            'username': username,
            'email': raw_email,
            'phone': raw_phone,
            'email_otp_token': email_token,
            'phone_otp_token': phone_token,
        })

        # Normalize the chosen contact only (either Email OR Mobile — never both required)
        email = ''
        phone = ''
        try:
            if contact_method == 'email' and raw_email:
                email = normalize_email(raw_email)
                context['email'] = email
            if contact_method == 'phone' and raw_phone:
                phone = normalize_phone(raw_phone)
                context['phone'] = phone
        except ValueError as exc:
            messages.error(request, str(exc))
            return render(request, 'chat/register.html', context)

        # Keep UI badge state if the submitted token is valid
        email_otp = _consume_verified_otp(email_token, 'register', 'email', email) if email else None
        phone_otp = _consume_verified_otp(phone_token, 'register', 'phone', phone) if phone else None
        context['email_verified'] = bool(email_otp)
        context['phone_verified'] = bool(phone_otp)

        if not username:
            messages.error(request, 'Please choose a username.')
            return render(request, 'chat/register.html', context)

        if len(password) < 6:
            messages.error(request, 'Password must be at least 6 characters long.')
            return render(request, 'chat/register.html', context)

        if not email and not phone:
            label = 'email address' if contact_method == 'email' else 'mobile phone number'
            messages.error(request, f'Please enter and verify your {label}.')
            return render(request, 'chat/register.html', context)

        if User.objects.filter(username__iexact=username).exists():
            messages.error(request, 'Username already exists. Please choose another one.')
            return render(request, 'chat/register.html', context)

        if contact_method == 'email':
            if _find_user_by_contact('email', email):
                messages.error(request, 'This email address is already registered. Please use another email or sign in.')
                return render(request, 'chat/register.html', context)
            if not email_otp:
                messages.error(request, 'Please verify your email address with the OTP before creating your account.')
                return render(request, 'chat/register.html', context)

        if contact_method == 'phone':
            if _find_user_by_contact('phone', phone):
                messages.error(request, 'This mobile phone number is already registered. Please use another number or sign in.')
                return render(request, 'chat/register.html', context)
            if not phone_otp:
                messages.error(request, 'Please verify your mobile phone number with the OTP before creating your account.')
                return render(request, 'chat/register.html', context)

        try:
            with transaction.atomic():
                user = User.objects.create_user(
                    username=username,
                    email=email or '',
                    password=password,
                )
                UserContact.objects.create(
                    user=user,
                    email=email or None,
                    email_verified=bool(email_otp),
                    phone=phone or None,
                    phone_verified=bool(phone_otp),
                )
                UserProfile.objects.get_or_create(user=user)
                if email_otp:
                    email_otp.is_used = True
                    email_otp.save(update_fields=['is_used'])
                if phone_otp:
                    phone_otp.is_used = True
                    phone_otp.save(update_fields=['is_used'])
        except IntegrityError:
            messages.error(request, 'That username, email, or phone number is already registered.')
            return render(request, 'chat/register.html', context)

        messages.success(request, 'Account created and verified successfully! Please sign in.')
        return redirect('login')

    return render(request, 'chat/register.html', context)


def forgot_account(request):
    context = {
        'email_configured': is_email_configured(),
        'sms_configured': is_sms_configured(),
    }

    if request.method == 'POST':
        channel = (request.POST.get('channel') or 'email').strip().lower()
        raw_target = (request.POST.get('target') or '').strip()
        otp_token = (request.POST.get('otp_token') or '').strip()
        new_password = request.POST.get('new_password') or ''
        confirm_password = request.POST.get('confirm_password') or ''

        if channel not in ('email', 'phone'):
            messages.error(request, 'Invalid recovery channel.')
            return render(request, 'chat/forgot.html', context)

        try:
            target = normalize_email(raw_target) if channel == 'email' else normalize_phone(raw_target)
        except ValueError as exc:
            messages.error(request, str(exc))
            return render(request, 'chat/forgot.html', context)

        otp = _consume_verified_otp(otp_token, 'forgot', channel, target)
        if not otp:
            messages.error(request, 'Verification session expired. Please verify with OTP again.')
            return render(request, 'chat/forgot.html', context)

        user = _find_user_by_contact(channel, target)
        if not user:
            messages.error(request, 'No account found for that contact.')
            return render(request, 'chat/forgot.html', context)

        if len(new_password) < 6:
            messages.error(request, 'New password must be at least 6 characters long.')
            context.update({
                'verified_channel': channel,
                'verified_target': target,
                'verified_token': otp_token,
                **_get_contact_summary(user),
            })
            return render(request, 'chat/forgot.html', context)

        if new_password != confirm_password:
            messages.error(request, 'Passwords do not match.')
            context.update({
                'verified_channel': channel,
                'verified_target': target,
                'verified_token': otp_token,
                **_get_contact_summary(user),
            })
            return render(request, 'chat/forgot.html', context)

        with transaction.atomic():
            user.set_password(new_password)
            user.save(update_fields=['password'])
            otp.is_used = True
            otp.save(update_fields=['is_used'])

        messages.success(request, f'Password reset successful for "{user.username}"! Please sign in.')
        return redirect('login')

    return render(request, 'chat/forgot.html', context)


def user_login(request):
    if request.method == 'POST':
        identifier = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        remember_me = request.POST.get('remember_me') == 'on'

        auth_username = identifier
        if '@' in identifier:
            matched_user = User.objects.filter(email__iexact=identifier).first()
            if matched_user:
                auth_username = matched_user.username

        user = authenticate(
            request,
            username=auth_username,
            password=password
        )

        if user is not None:
            login(request, user)
            request.session.set_expiry(1209600 if remember_me else 0)
            return redirect('home')

        messages.error(request, 'Invalid email/username or password')

    return render(request, 'chat/login.html')


def user_logout(request):
    logout(request)
    return redirect('login')
