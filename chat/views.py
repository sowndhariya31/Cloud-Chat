import json
import os
import secrets
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import User
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from PIL import Image

from .models import (
    BlockedUser,
    ChatBackup,
    ChatGroup,
    ChatPreference,
    GroupActivityLog,
    GroupEvent,
    GroupEventRSVP,
    GroupJoinRequest,
    GroupMembership,
    GroupMessage,
    GroupMessageEditHistory,
    GroupMessageReaction,
    GroupPoll,
    GroupPollOption,
    GroupPollVote,
    Message,
    MessageBookmark,
    MessageDeletion,
    MessageDraft,
    MessageEditHistory,
    MessageReaction,
    ScheduledMessage,
    UserAppearance,
    UserProfile,
    UserStatus,
)


ALLOWED_FILE_EXTENSIONS = {
    '.pdf', '.doc', '.docx', '.txt', '.xls', '.xlsx',
    '.ppt', '.pptx', '.csv', '.zip', '.json', '.md',
}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB

ALLOWED_AUDIO_EXTENSIONS = {'.webm', '.ogg', '.mp4', '.m4a', '.wav', '.mp3'}
MAX_VOICE_SIZE = 10 * 1024 * 1024  # 10 MB

MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB


def is_blocked_between(user_a, user_b):
    """Return True if either user has blocked the other."""
    return BlockedUser.objects.filter(
        Q(blocker=user_a, blocked=user_b) |
        Q(blocker=user_b, blocked=user_a)
    ).exists()


def get_or_create_profile(user):
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile


def get_reaction_summary(message):
    """Return aggregated reaction list: [{emoji, count, users}]."""
    grouped = {}
    for reaction in message.reactions.all():
        entry = grouped.setdefault(
            reaction.emoji,
            {'emoji': reaction.emoji, 'count': 0, 'users': []}
        )
        entry['count'] += 1
        entry['users'].append(reaction.user.username)
    return list(grouped.values())


def build_reply_metadata(reply_message):
    if not reply_message:
        return None, '', '', ''
    reply_to_username = reply_message.sender.username
    reply_to_image_url = ''
    if reply_message.is_deleted_for_everyone:
        reply_to_text = 'This message was deleted'
    elif getattr(reply_message, 'is_encrypted', False):
        reply_to_text = '🔒 Encrypted message'
    elif reply_message.message:
        reply_to_text = reply_message.message[:100]
    elif reply_message.image:
        reply_to_text = '📷 Image'
        reply_to_image_url = reply_message.image.url
    elif reply_message.voice_message:
        reply_to_text = '🎤 Voice message'
    elif reply_message.file:
        reply_to_text = f'📄 {reply_message.file_name or "Document"}'
    else:
        reply_to_text = 'Original message'
    return reply_message.id, reply_to_text, reply_to_username, reply_to_image_url


def validate_image_file(uploaded_image):
    if not uploaded_image:
        return 'Please select an image.'
    if uploaded_image.size > MAX_IMAGE_SIZE:
        return 'Image size must be below 5 MB.'
    try:
        image = Image.open(uploaded_image)
        image.verify()
        if image.format not in ['JPEG', 'PNG', 'GIF', 'WEBP']:
            raise ValueError('Unsupported image format.')
        uploaded_image.seek(0)
    except Exception:
        return 'Please upload a valid JPG, PNG, GIF or WEBP image.'
    return None


def get_direct_room_group(user_id_a, user_id_b):
    room_name = '_'.join(sorted([str(user_id_a), str(user_id_b)]))
    return f'chat_{room_name}'


def get_group_room_name(group_id):
    return f'group_{group_id}'


def broadcast_event(group_name, payload):
    channel_layer = get_channel_layer()
    if channel_layer:
        async_to_sync(channel_layer.group_send)(group_name, payload)


# USER REGISTRATION
def register(request):
    if request.method == 'POST':
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            UserProfile.objects.get_or_create(user=user)
            return redirect('login')
    else:
        form = UserCreationForm()
    return render(request, 'chat/register.html', {'form': form})


# BROADCAST REAL-TIME PROFILE UPDATES TO ALL OPEN WINDOWS
def broadcast_profile_update(user, old_username, changed_fields):
    user_profile = get_or_create_profile(user)
    broadcast_event('online_users', {
        'type': 'profile_updated',
        'user_id': user.id,
        'username': user.username,
        'old_username': old_username,
        'avatar_url': user_profile.avatar.url if user_profile.avatar else '',
        'bio': user_profile.bio or '',
        'status_message': user_profile.status_message or '',
        'changed_fields': list(changed_fields),
    })


# USER PROFILE, USERNAME, BIO, STATUS MESSAGE, AVATAR & NOTIFICATIONS
@login_required
def profile(request):
    user_profile = get_or_create_profile(request.user)
    error = ''
    success = ''
    old_username = request.user.username

    if request.method == 'POST':
        action = request.POST.get('action', 'save')
        changed_fields = []

        if action == 'remove_avatar':
            if user_profile.avatar:
                user_profile.avatar.delete(save=False)
                user_profile.avatar = None
                user_profile.save(update_fields=['avatar', 'updated_at'])
                changed_fields.append('avatar')
            success = 'Profile picture removed.'
            if changed_fields:
                broadcast_profile_update(request.user, old_username, changed_fields)
        else:
            new_username = (request.POST.get('username') or request.user.username).strip()
            if new_username != request.user.username:
                validator = UnicodeUsernameValidator()
                try:
                    if not new_username or len(new_username) > 150:
                        raise ValidationError('Username must be between 1 and 150 characters.')
                    validator(new_username)
                    if User.objects.filter(username__iexact=new_username).exclude(id=request.user.id).exists():
                        raise ValidationError('That username is already taken.')
                    request.user.username = new_username
                    request.user.save(update_fields=['username'])
                    changed_fields.append('username')
                except ValidationError as exc:
                    error = exc.messages[0]

            bio = (request.POST.get('bio') or '').strip()[:250]
            if bio != user_profile.bio:
                user_profile.bio = bio
                changed_fields.append('bio')

            status_message = (request.POST.get('status_message') or '').strip()[:120]
            if status_message != user_profile.status_message:
                user_profile.status_message = status_message
                changed_fields.append('status_message')

            user_profile.profile_notifications = request.POST.get('profile_notifications') in ('on', '1', 'true')

            avatar_file = request.FILES.get('avatar')
            if avatar_file and not error:
                img_error = validate_image_file(avatar_file)
                if img_error:
                    error = img_error
                else:
                    if user_profile.avatar:
                        user_profile.avatar.delete(save=False)
                    user_profile.avatar = avatar_file
                    changed_fields.append('avatar')

            if not error:
                user_profile.save()
                success = 'Profile updated successfully! Changes are live in open chat windows.'
                if changed_fields:
                    broadcast_profile_update(request.user, old_username, changed_fields)

    return render(request, 'chat/profile.html', {
        'profile': user_profile,
        'error': error,
        'success': success,
    })


# QUICK UPDATE STATUS MESSAGE & PROFILE NOTIFICATION PREFERENCE (AJAX)
@login_required
def update_status_message(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        data = request.POST

    user_profile = get_or_create_profile(request.user)
    changed_fields = []
    if 'status_message' in data:
        new_status = (data.get('status_message') or '').strip()[:120]
        if new_status != user_profile.status_message:
            user_profile.status_message = new_status
            changed_fields.append('status_message')
    if 'profile_notifications' in data:
        user_profile.profile_notifications = bool(data['profile_notifications'])

    user_profile.save()
    if changed_fields:
        broadcast_profile_update(request.user, request.user.username, changed_fields)

    return JsonResponse({
        'success': True,
        'status_message': user_profile.status_message,
        'profile_notifications': user_profile.profile_notifications,
    })


# CHAT HOME PAGE (1-to-1 and Group Chat)
@login_required
def home(request):
    status, created = UserStatus.objects.get_or_create(user=request.user)
    if not created:
        status.save()

    my_profile = get_or_create_profile(request.user)

    users = list(
        User.objects.exclude(id=request.user.id).select_related('status', 'profile')
    )
    groups = list(
        ChatGroup.objects.filter(members=request.user)
        .annotate(member_count=Count('members'))
        .order_by('-created_at', 'name')
    )

    blocked_ids = set(
        BlockedUser.objects.filter(blocker=request.user)
        .values_list('blocked_id', flat=True)
    )
    blocked_by_ids = set(
        BlockedUser.objects.filter(blocked=request.user)
        .values_list('blocker_id', flat=True)
    )

    unread_counts = dict(
        Message.objects.filter(
            receiver=request.user,
            is_read=False,
            is_deleted_for_everyone=False,
        )
        .exclude(deletions__user=request.user)
        .values('sender_id')
        .annotate(total=Count('id'))
        .values_list('sender_id', 'total')
    )

    user_draft_ids = set(
        MessageDraft.objects.filter(user=request.user, receiver__isnull=False)
        .exclude(content='')
        .values_list('receiver_id', flat=True)
    )
    group_draft_ids = set(
        MessageDraft.objects.filter(user=request.user, group__isnull=False)
        .exclude(content='')
        .values_list('group_id', flat=True)
    )

    # Load user appearance settings (theme, background, font size)
    appearance, _ = UserAppearance.objects.get_or_create(user=request.user)

    # Load all chat preferences for current user
    user_prefs_map = {}
    group_prefs_map = {}
    for pref in ChatPreference.objects.filter(user=request.user):
        if pref.peer_id:
            user_prefs_map[pref.peer_id] = pref
        elif pref.group_id:
            group_prefs_map[pref.group_id] = pref

    default_categories = ['General', 'Work', 'Friends', 'Family', 'Study']
    custom_categories = set()

    online_limit = timezone.now() - timedelta(minutes=2)
    for user in users:
        user.is_online = (
            hasattr(user, 'status') and user.status.last_seen >= online_limit
        )
        user.avatar_url = (
            user.profile.avatar.url
            if hasattr(user, 'profile') and user.profile.avatar
            else ''
        )
        user.status_message = (
            user.profile.status_message
            if hasattr(user, 'profile') and user.profile.status_message
            else ''
        )
        user.last_seen_display = (
            timezone.localtime(user.status.last_seen).strftime('%d %b, %I:%M %p')
            if hasattr(user, 'status')
            else ''
        )
        user.unread_count = unread_counts.get(user.id, 0)
        user.is_blocked_by_me = user.id in blocked_ids
        user.has_draft = user.id in user_draft_ids
        pref = user_prefs_map.get(user.id)
        user.pref_category = pref.category if pref and pref.category else 'General'
        user.pref_label = pref.custom_label if pref else ''
        user.pref_label_color = pref.label_color if pref and pref.label_color else '#2563eb'
        user.is_favorite = pref.is_favorite if pref else False
        user.is_locked = pref.is_locked if pref else False
        user.is_hidden = pref.is_hidden if pref else False
        user.is_archived = pref.is_archived if pref else False
        if user.pref_category not in default_categories:
            custom_categories.add(user.pref_category)

    # Sort favorites first
    users.sort(key=lambda u: (not u.is_favorite, u.username.lower()))

    for grp in groups:
        grp.has_draft = grp.id in group_draft_ids
        grp.avatar_url = grp.avatar.url if grp.avatar else ''
        pref = group_prefs_map.get(grp.id)
        grp.pref_category = pref.category if pref and pref.category else 'General'
        grp.pref_label = pref.custom_label if pref else ''
        grp.pref_label_color = pref.label_color if pref and pref.label_color else '#2563eb'
        grp.is_favorite = pref.is_favorite if pref else False
        grp.is_locked = pref.is_locked if pref else False
        grp.is_hidden = pref.is_hidden if pref else False
        grp.is_archived = pref.is_archived if pref else False
        if grp.pref_category not in default_categories:
            custom_categories.add(grp.pref_category)

    groups.sort(key=lambda g: (not g.is_favorite, g.name.lower()))

    all_categories = default_categories + sorted(custom_categories)
    archived_users = [u for u in users if u.is_archived and not u.is_hidden]
    hidden_users = [u for u in users if u.is_hidden]
    visible_users = [u for u in users if not u.is_archived and not u.is_hidden]

    archived_groups = [g for g in groups if g.is_archived and not g.is_hidden]
    hidden_groups = [g for g in groups if g.is_hidden]
    visible_groups = [g for g in groups if not g.is_archived and not g.is_hidden]

    unlocked_chats = set(request.session.get('unlocked_chats', []))
    selected_chat_locked = False
    selected_pref = None
    my_group_role = ''
    is_group_admin_flag = False
    can_post_in_group = True
    can_edit_group_info = False
    pinned_group_messages = []
    pending_join_count = 0
    group_invite_url = ''

    selected_user = None
    selected_user_profile = None
    selected_group = None
    chat_messages = []
    group_messages = []
    group_members = []
    available_users_to_add = []
    is_blocked_by_me = False
    has_blocked_me = False
    bookmarked_ids = set()
    initial_draft = ''
    scheduled_count = 0

    user_id = request.GET.get('user')
    group_id = request.GET.get('group')

    if group_id:
        selected_group = get_object_or_404(
            ChatGroup.objects.filter(members=request.user),
            id=group_id
        )
        if not selected_group.invite_code:
            selected_group.invite_code = secrets.token_urlsafe(12)
            selected_group.save(update_fields=['invite_code'])
        group_invite_url = request.build_absolute_uri(f'/join/{selected_group.invite_code}/')

        my_membership, _ = GroupMembership.objects.get_or_create(
            group=selected_group,
            user=request.user,
            defaults={'role': 'owner' if selected_group.creator_id == request.user.id else 'member'}
        )
        if selected_group.creator_id == request.user.id and my_membership.role != 'owner':
            my_membership.role = 'owner'
            my_membership.save(update_fields=['role'])
        else:
            my_membership.save(update_fields=['last_active_at'])

        my_group_role = my_membership.role
        is_group_admin_flag = my_group_role in ('owner', 'admin')
        can_post_in_group = (not selected_group.only_admins_can_post) or my_group_role in ('owner', 'admin', 'moderator')
        can_edit_group_info = (not selected_group.only_admins_can_edit_info) or is_group_admin_flag

        selected_pref = group_prefs_map.get(selected_group.id)
        if selected_pref and selected_pref.is_locked and f'group:{selected_group.id}' not in unlocked_chats:
            selected_chat_locked = True
        group_members = list(
            selected_group.members.select_related('profile', 'status').order_by('username')
        )
        membership_map = {
            gm.user_id: gm
            for gm in GroupMembership.objects.filter(group=selected_group)
        }
        for member in group_members:
            member.avatar_url = (
                member.profile.avatar.url
                if hasattr(member, 'profile') and member.profile.avatar
                else ''
            )
            member.is_online = (
                hasattr(member, 'status') and member.status.last_seen >= online_limit
            )
            ms = membership_map.get(member.id)
            if not ms:
                role = 'owner' if member.id == selected_group.creator_id else 'member'
                ms = GroupMembership.objects.create(group=selected_group, user=member, role=role)
            member.group_role = ms.role
            member.last_active_at = ms.last_active_at
        member_ids = {m.id for m in group_members}
        available_users_to_add = [u for u in users if u.id not in member_ids]
        pending_join_count = GroupJoinRequest.objects.filter(
            group=selected_group, status='pending'
        ).count() if is_group_admin_flag else 0

        if not selected_chat_locked:
            group_messages = list(
                GroupMessage.objects.filter(group=selected_group)
                .select_related(
                    'sender', 'sender__profile', 'forwarded_from',
                    'reply_to', 'reply_to__sender', 'pinned_by'
                )
                .prefetch_related('reactions', 'reactions__user')
                .order_by('timestamp', 'id')
            )
            bookmarked_ids = set(
                MessageBookmark.objects.filter(
                    user=request.user,
                    group_message__group=selected_group
                ).values_list('group_message_id', flat=True)
            )
            for gm in group_messages:
                gm.is_bookmarked = gm.id in bookmarked_ids
                gm.reaction_summary = get_reaction_summary(gm)
            pinned_group_messages = [gm for gm in group_messages if gm.is_pinned and not gm.is_deleted_for_everyone]
        draft_obj = MessageDraft.objects.filter(user=request.user, group=selected_group).first()
        initial_draft = draft_obj.content if draft_obj else ''
        scheduled_count = ScheduledMessage.objects.filter(
            sender=request.user, group=selected_group, is_sent=False, is_cancelled=False
        ).count()

    elif user_id:
        selected_user = get_object_or_404(
            User.objects.exclude(id=request.user.id),
            id=user_id
        )
        selected_user_profile = get_or_create_profile(selected_user)
        is_blocked_by_me = selected_user.id in blocked_ids
        has_blocked_me = selected_user.id in blocked_by_ids
        selected_pref = user_prefs_map.get(selected_user.id)
        if selected_pref and selected_pref.is_locked and f'user:{selected_user.id}' not in unlocked_chats:
            selected_chat_locked = True

        if request.method == 'POST' and not (is_blocked_by_me or has_blocked_me) and not selected_chat_locked:
            message_text = request.POST.get('message', '').strip()
            if message_text:
                Message.objects.create(
                    sender=request.user,
                    receiver=selected_user,
                    message=message_text
                )
            return redirect(f'{request.path}?user={selected_user.id}')

        if not selected_chat_locked:
            chat_messages = list(
                Message.objects.filter(
                    Q(sender=request.user, receiver=selected_user) |
                    Q(sender=selected_user, receiver=request.user)
                )
                .exclude(deletions__user=request.user)
                .select_related(
                    'sender', 'receiver', 'forwarded_from',
                    'reply_to', 'reply_to__sender'
                )
                .prefetch_related('reactions', 'reactions__user')
                .order_by('timestamp', 'id')
            )
            bookmarked_ids = set(
                MessageBookmark.objects.filter(
                    user=request.user,
                    message__in=chat_messages
                ).values_list('message_id', flat=True)
            )
            for msg in chat_messages:
                msg.reaction_summary = get_reaction_summary(msg)
                msg.is_bookmarked = msg.id in bookmarked_ids
        draft_obj = MessageDraft.objects.filter(user=request.user, receiver=selected_user).first()
        initial_draft = draft_obj.content if draft_obj else ''
        scheduled_count = ScheduledMessage.objects.filter(
            sender=request.user, receiver=selected_user, is_sent=False, is_cancelled=False
        ).count()

    # Optional private reply prefill from group chat
    quote_from = (request.GET.get('quote_from') or '').strip()
    quote_text = (request.GET.get('quote_text') or '').strip()
    if quote_text and not initial_draft:
        prefix = f'{quote_from}: ' if quote_from else ''
        initial_draft = f'> {prefix}"{quote_text[:300]}"\n\n'

    selected_user_last_seen = ''
    if selected_user and hasattr(selected_user, 'status'):
        selected_user_last_seen = timezone.localtime(selected_user.status.last_seen).strftime('%d %b, %I:%M %p')
    selected_user_is_online = bool(
        selected_user and hasattr(selected_user, 'status') and selected_user.status.last_seen >= online_limit
    )

    response = render(request, 'chat/home.html', {
        'users': users,
        'visible_users': visible_users,
        'archived_users': archived_users,
        'hidden_users': hidden_users,
        'groups': groups,
        'visible_groups': visible_groups,
        'archived_groups': archived_groups,
        'hidden_groups': hidden_groups,
        'archived_count': len(archived_users) + len(archived_groups),
        'hidden_count': len(hidden_users) + len(hidden_groups),
        'all_categories': all_categories,
        'appearance': appearance,
        'selected_pref': selected_pref,
        'selected_chat_locked': selected_chat_locked,
        'my_profile': my_profile,
        'selected_user': selected_user,
        'selected_user_profile': selected_user_profile,
        'selected_user_last_seen': selected_user_last_seen,
        'selected_user_is_online': selected_user_is_online,
        'selected_group': selected_group,
        'chat_messages': chat_messages,
        'group_messages': group_messages,
        'group_members': group_members,
        'available_users_to_add': available_users_to_add,
        'is_blocked_by_me': is_blocked_by_me,
        'has_blocked_me': has_blocked_me,
        'can_chat': not (is_blocked_by_me or has_blocked_me),
        'peer_public_key': selected_user_profile.public_key if selected_user_profile else '',
        'initial_draft': initial_draft,
        'scheduled_count': scheduled_count,
        'my_group_role': my_group_role,
        'is_group_admin': is_group_admin_flag,
        'can_post_in_group': can_post_in_group,
        'can_edit_group_info': can_edit_group_info,
        'pinned_group_messages': pinned_group_messages,
        'pending_join_count': pending_join_count,
        'group_invite_url': group_invite_url,
    })
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate'
    return response


# RESOLVE TARGET (1-to-1 user OR group) AND OPTIONAL REPLY
def _resolve_target_and_reply(request):
    group_id = (request.POST.get('group_id') or '').strip()
    user_id = (request.POST.get('user_id') or '').strip()
    reply_to_id = (request.POST.get('reply_to_id') or '').strip()

    if group_id:
        group = get_object_or_404(
            ChatGroup.objects.filter(members=request.user),
            id=group_id
        )
        reply_message = None
        if reply_to_id:
            try:
                reply_id_int = int(reply_to_id)
            except (ValueError, TypeError):
                return None, None, None, JsonResponse({
                    'success': False, 'error': 'Invalid reply message ID.'
                }, status=400)
            reply_message = GroupMessage.objects.select_related('sender').filter(
                group=group, id=reply_id_int
            ).first()
            if not reply_message:
                return None, None, None, JsonResponse({
                    'success': False, 'error': 'Original reply message was not found.'
                }, status=400)
        return None, group, reply_message, None

    if not user_id:
        return None, None, None, JsonResponse({
            'success': False, 'error': 'Missing recipient.'
        }, status=400)

    receiver = get_object_or_404(
        User.objects.exclude(id=request.user.id),
        id=user_id
    )
    if is_blocked_between(request.user, receiver):
        return None, None, None, JsonResponse({
            'success': False, 'error': 'Messaging is blocked between you and this user.'
        }, status=403)

    reply_message = None
    if reply_to_id:
        try:
            reply_id_int = int(reply_to_id)
        except (ValueError, TypeError):
            return None, None, None, JsonResponse({
                'success': False, 'error': 'Invalid reply message ID.'
            }, status=400)
        reply_message = Message.objects.select_related('sender').filter(
            Q(sender=request.user, receiver=receiver) |
            Q(sender=receiver, receiver=request.user),
            id=reply_id_int
        ).first()
        if not reply_message:
            return None, None, None, JsonResponse({
                'success': False, 'error': 'Original reply message was not found.'
            }, status=400)

    return receiver, None, reply_message, None


# IMAGE UPLOAD (1-to-1 and Group)
@login_required
def upload_image(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    receiver, group, reply_message, err_resp = _resolve_target_and_reply(request)
    if err_resp:
        return err_resp

    uploaded_image = request.FILES.get('image')
    img_error = validate_image_file(uploaded_image)
    if img_error:
        return JsonResponse({'success': False, 'error': img_error}, status=400)

    if group:
        message = GroupMessage.objects.create(
            group=group,
            sender=request.user,
            message='',
            image=uploaded_image,
            reply_to=reply_message,
        )
        room_group_name = get_group_room_name(group.id)
        event_type = 'group_chat_message'
    else:
        message = Message.objects.create(
            sender=request.user,
            receiver=receiver,
            message='',
            image=uploaded_image,
            reply_to=reply_message,
        )
        room_group_name = get_direct_room_group(request.user.id, receiver.id)
        event_type = 'chat_message'

    image_url = message.image.url
    rep_id, rep_text, rep_user, rep_img = build_reply_metadata(reply_message)

    print(
        f"[upload_image] target={'group:' + str(group.id) if group else 'user:' + str(receiver.id)} "
        f"msg={message.id} raw_reply_to_id={request.POST.get('reply_to_id')!r} "
        f"saved_reply_to_id={message.reply_to_id}"
    )

    payload = {
        'type': event_type,
        'message': '',
        'username': request.user.username,
        'message_id': message.id,
        'image_url': image_url,
        'reply_to_id': rep_id,
        'reply_to_text': rep_text,
        'reply_to_username': rep_user,
        'reply_to_image_url': rep_img,
    }
    broadcast_event(room_group_name, payload)

    return JsonResponse({
        'success': True,
        'message_id': message.id,
        'username': request.user.username,
        'image_url': image_url,
        'reply_to_id': rep_id,
        'reply_to_text': rep_text,
        'reply_to_username': rep_user,
        'reply_to_image_url': rep_img,
    })


# FILE / DOCUMENT UPLOAD (1-to-1 and Group)
@login_required
def upload_file(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    receiver, group, reply_message, err_resp = _resolve_target_and_reply(request)
    if err_resp:
        return err_resp

    uploaded_file = request.FILES.get('file')
    if not uploaded_file:
        return JsonResponse({'success': False, 'error': 'Please select a file.'}, status=400)
    if uploaded_file.size > MAX_FILE_SIZE:
        return JsonResponse({'success': False, 'error': 'File size must be below 10 MB.'}, status=400)

    original_name = os.path.basename(uploaded_file.name)[:255]
    ext = os.path.splitext(original_name)[1].lower()
    if ext not in ALLOWED_FILE_EXTENSIONS:
        return JsonResponse({
            'success': False,
            'error': 'Unsupported file type. Allowed: PDF, DOC, DOCX, TXT, XLS, XLSX, PPT, PPTX, CSV, ZIP, JSON, MD.'
        }, status=400)

    if group:
        message = GroupMessage.objects.create(
            group=group,
            sender=request.user,
            message='',
            file=uploaded_file,
            file_name=original_name,
            reply_to=reply_message,
        )
        room_group_name = get_group_room_name(group.id)
        event_type = 'group_chat_message'
    else:
        message = Message.objects.create(
            sender=request.user,
            receiver=receiver,
            message='',
            file=uploaded_file,
            file_name=original_name,
            reply_to=reply_message,
        )
        room_group_name = get_direct_room_group(request.user.id, receiver.id)
        event_type = 'chat_message'

    file_url = message.file.url
    rep_id, rep_text, rep_user, rep_img = build_reply_metadata(reply_message)

    broadcast_event(room_group_name, {
        'type': event_type,
        'message': '',
        'username': request.user.username,
        'message_id': message.id,
        'file_url': file_url,
        'file_name': original_name,
        'reply_to_id': rep_id,
        'reply_to_text': rep_text,
        'reply_to_username': rep_user,
        'reply_to_image_url': rep_img,
    })

    return JsonResponse({
        'success': True,
        'message_id': message.id,
        'username': request.user.username,
        'file_url': file_url,
        'file_name': original_name,
        'reply_to_id': rep_id,
        'reply_to_text': rep_text,
        'reply_to_username': rep_user,
        'reply_to_image_url': rep_img,
    })


# VOICE MESSAGE UPLOAD (1-to-1 and Group)
@login_required
def upload_voice(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    receiver, group, reply_message, err_resp = _resolve_target_and_reply(request)
    if err_resp:
        return err_resp

    uploaded_audio = request.FILES.get('voice')
    if not uploaded_audio:
        return JsonResponse({'success': False, 'error': 'No voice recording received.'}, status=400)
    if uploaded_audio.size > MAX_VOICE_SIZE:
        return JsonResponse({'success': False, 'error': 'Voice message must be below 10 MB.'}, status=400)

    ext = os.path.splitext(uploaded_audio.name)[1].lower()
    if ext not in ALLOWED_AUDIO_EXTENSIONS:
        ext = '.webm'
        uploaded_audio.name = f'voice_{request.user.id}{ext}'

    if group:
        message = GroupMessage.objects.create(
            group=group,
            sender=request.user,
            message='',
            voice_message=uploaded_audio,
            reply_to=reply_message,
        )
        room_group_name = get_group_room_name(group.id)
        event_type = 'group_chat_message'
    else:
        message = Message.objects.create(
            sender=request.user,
            receiver=receiver,
            message='',
            voice_message=uploaded_audio,
            reply_to=reply_message,
        )
        room_group_name = get_direct_room_group(request.user.id, receiver.id)
        event_type = 'chat_message'

    voice_url = message.voice_message.url
    rep_id, rep_text, rep_user, rep_img = build_reply_metadata(reply_message)

    broadcast_event(room_group_name, {
        'type': event_type,
        'message': '',
        'username': request.user.username,
        'message_id': message.id,
        'voice_url': voice_url,
        'reply_to_id': rep_id,
        'reply_to_text': rep_text,
        'reply_to_username': rep_user,
        'reply_to_image_url': rep_img,
    })

    return JsonResponse({
        'success': True,
        'message_id': message.id,
        'username': request.user.username,
        'voice_url': voice_url,
        'reply_to_id': rep_id,
        'reply_to_text': rep_text,
        'reply_to_username': rep_user,
        'reply_to_image_url': rep_img,
    })


# FORWARD MESSAGE (to user or group)
@login_required
def forward_message(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON payload.'}, status=400)

    source_type = data.get('source_type', 'direct')
    source_id = data.get('message_id')
    target_user_id = data.get('target_user_id')
    target_group_id = data.get('target_group_id')
    forwarded_plaintext = data.get('plaintext_override')

    if not source_id:
        return JsonResponse({'success': False, 'error': 'Missing message ID.'}, status=400)

    if source_type == 'group':
        source_msg = GroupMessage.objects.select_related('sender', 'group').filter(
            id=source_id,
            group__members=request.user,
            is_deleted_for_everyone=False,
        ).first()
    else:
        source_msg = Message.objects.select_related('sender').filter(
            Q(sender=request.user) | Q(receiver=request.user),
            id=source_id,
            is_deleted_for_everyone=False,
        ).first()

    if not source_msg:
        return JsonResponse({'success': False, 'error': 'Message not found.'}, status=404)

    text_to_send = (
        forwarded_plaintext
        if isinstance(forwarded_plaintext, str)
        else source_msg.message
    )
    if getattr(source_msg, 'is_encrypted', False) and not isinstance(forwarded_plaintext, str):
        return JsonResponse({
            'success': False,
            'error': 'Encrypted message could not be decrypted for forwarding.'
        }, status=400)

    def copy_field_file(field):
        if not field:
            return None
        try:
            field.open('rb')
            content = field.read()
            field.close()
            return ContentFile(content, name=os.path.basename(field.name))
        except Exception:
            return None

    new_image = copy_field_file(source_msg.image)
    new_file = copy_field_file(source_msg.file)
    new_voice = copy_field_file(source_msg.voice_message)

    if target_group_id:
        target_group = get_object_or_404(
            ChatGroup.objects.filter(members=request.user),
            id=target_group_id
        )
        new_msg = GroupMessage.objects.create(
            group=target_group,
            sender=request.user,
            message=text_to_send,
            image=new_image,
            file=new_file,
            file_name=source_msg.file_name or '',
            voice_message=new_voice,
            forwarded_from=source_msg.sender,
        )
        broadcast_event(get_group_room_name(target_group.id), {
            'type': 'group_chat_message',
            'message': new_msg.message,
            'username': request.user.username,
            'message_id': new_msg.id,
            'image_url': new_msg.image.url if new_msg.image else None,
            'file_url': new_msg.file.url if new_msg.file else None,
            'file_name': new_msg.file_name,
            'voice_url': new_msg.voice_message.url if new_msg.voice_message else None,
            'forwarded_from': source_msg.sender.username,
        })
        return JsonResponse({'success': True, 'target': f'group:{target_group.id}', 'message_id': new_msg.id})

    if target_user_id:
        target_user = get_object_or_404(
            User.objects.exclude(id=request.user.id),
            id=target_user_id
        )
        if is_blocked_between(request.user, target_user):
            return JsonResponse({
                'success': False,
                'error': 'Cannot forward to a blocked user.'
            }, status=403)
        new_msg = Message.objects.create(
            sender=request.user,
            receiver=target_user,
            message=text_to_send,
            image=new_image,
            file=new_file,
            file_name=source_msg.file_name or '',
            voice_message=new_voice,
            forwarded_from=source_msg.sender,
        )
        broadcast_event(get_direct_room_group(request.user.id, target_user.id), {
            'type': 'chat_message',
            'message': new_msg.message,
            'username': request.user.username,
            'message_id': new_msg.id,
            'image_url': new_msg.image.url if new_msg.image else None,
            'file_url': new_msg.file.url if new_msg.file else None,
            'file_name': new_msg.file_name,
            'voice_url': new_msg.voice_message.url if new_msg.voice_message else None,
            'forwarded_from': source_msg.sender.username,
            'is_encrypted': False,
        })
        return JsonResponse({'success': True, 'target': f'user:{target_user.id}', 'message_id': new_msg.id})

    return JsonResponse({'success': False, 'error': 'Please choose a recipient.'}, status=400)


# SEARCH MESSAGES WITH FILTERS (type, sender, date range, unread, bookmarked)
@login_required
def search_messages(request):
    query = (request.GET.get('q') or '').strip()
    user_id = (request.GET.get('user_id') or '').strip()
    group_id = (request.GET.get('group_id') or '').strip()
    msg_type = (request.GET.get('msg_type') or 'all').strip().lower()
    sender_id = (request.GET.get('sender_id') or '').strip()
    date_from = (request.GET.get('date_from') or '').strip()
    date_to = (request.GET.get('date_to') or '').strip()
    unread_only = request.GET.get('unread_only') in ('1', 'true', 'yes')

    def apply_filters(qs, is_group=False):
        if query:
            qs = qs.filter(Q(message__icontains=query) | Q(file_name__icontains=query))
        if sender_id.isdigit():
            qs = qs.filter(sender_id=int(sender_id))
        if date_from:
            from datetime import datetime as _dt, time as _time
            try:
                d_from = _dt.strptime(date_from, '%Y-%m-%d').date()
                start_dt = timezone.make_aware(_dt.combine(d_from, _time.min), timezone.get_current_timezone())
                qs = qs.filter(timestamp__gte=start_dt)
            except ValueError:
                pass
        if date_to:
            from datetime import datetime as _dt, time as _time
            try:
                d_to = _dt.strptime(date_to, '%Y-%m-%d').date()
                end_dt = timezone.make_aware(_dt.combine(d_to, _time.max), timezone.get_current_timezone())
                qs = qs.filter(timestamp__lte=end_dt)
            except ValueError:
                pass
        if msg_type == 'text':
            qs = qs.exclude(message='').filter(
                Q(image='') | Q(image__isnull=True),
                Q(file='') | Q(file__isnull=True),
                Q(voice_message='') | Q(voice_message__isnull=True),
            )
        elif msg_type == 'image':
            qs = qs.exclude(image='').exclude(image__isnull=True)
        elif msg_type == 'file':
            qs = qs.exclude(file='').exclude(file__isnull=True)
        elif msg_type == 'voice':
            qs = qs.exclude(voice_message='').exclude(voice_message__isnull=True)
        elif msg_type == 'bookmarked':
            if is_group:
                b_ids = MessageBookmark.objects.filter(
                    user=request.user, group_message__isnull=False
                ).values_list('group_message_id', flat=True)
            else:
                b_ids = MessageBookmark.objects.filter(
                    user=request.user, message__isnull=False
                ).values_list('message_id', flat=True)
            qs = qs.filter(id__in=b_ids)
        if unread_only and not is_group:
            qs = qs.filter(receiver=request.user, is_read=False)
        return qs

    if group_id:
        group = get_object_or_404(
            ChatGroup.objects.filter(members=request.user),
            id=group_id
        )
        qs = GroupMessage.objects.filter(
            group=group, is_deleted_for_everyone=False
        ).select_related('sender')
        qs = apply_filters(qs, is_group=True).order_by('-timestamp')[:100]
        return JsonResponse({
            'results': [
                {
                    'id': m.id,
                    'username': m.sender.username,
                    'snippet': (m.message or m.file_name or ('Image' if m.image else ('Voice' if m.voice_message else '')))[:120],
                    'timestamp': m.timestamp.strftime('%d %b %Y, %I:%M %p'),
                }
                for m in qs
            ]
        })

    if user_id:
        other_user = get_object_or_404(
            User.objects.exclude(id=request.user.id),
            id=user_id
        )
        qs = Message.objects.filter(
            Q(sender=request.user, receiver=other_user) |
            Q(sender=other_user, receiver=request.user),
            is_deleted_for_everyone=False,
            is_encrypted=False,
        ).exclude(deletions__user=request.user).select_related('sender')
        qs = apply_filters(qs, is_group=False).order_by('-timestamp')[:100]
        return JsonResponse({
            'results': [
                {
                    'id': m.id,
                    'username': m.sender.username,
                    'snippet': (m.message or m.file_name or ('Image' if m.image else ('Voice' if m.voice_message else '')))[:120],
                    'timestamp': m.timestamp.strftime('%d %b %Y, %I:%M %p'),
                }
                for m in qs
            ]
        })

    return JsonResponse({'results': []})


# BLOCK / UNBLOCK USER
@login_required
def toggle_block(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        data = request.POST

    target_user_id = data.get('user_id')
    target_user = get_object_or_404(
        User.objects.exclude(id=request.user.id),
        id=target_user_id
    )

    existing = BlockedUser.objects.filter(
        blocker=request.user,
        blocked=target_user
    ).first()

    if existing:
        existing.delete()
        blocked = False
    else:
        BlockedUser.objects.create(
            blocker=request.user,
            blocked=target_user
        )
        blocked = True

    broadcast_event(get_direct_room_group(request.user.id, target_user.id), {
        'type': 'block_status',
        'blocker_username': request.user.username,
        'blocked_username': target_user.username,
        'is_blocked': blocked,
    })

    return JsonResponse({'success': True, 'is_blocked': blocked})


# SAVE USER'S E2EE PUBLIC KEY
@login_required
def save_public_key(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    public_key = data.get('public_key')
    if not isinstance(public_key, str) or len(public_key) < 20 or len(public_key) > 4096:
        return JsonResponse({'success': False, 'error': 'Invalid public key.'}, status=400)

    # Validate JSON JWK shape
    try:
        jwk = json.loads(public_key)
        if jwk.get('kty') != 'EC' or jwk.get('crv') != 'P-256' or not jwk.get('x') or not jwk.get('y'):
            raise ValueError('Not an EC P-256 public key')
        # Ensure no private key parameter 'd' is ever sent to the server
        if 'd' in jwk:
            return JsonResponse({'success': False, 'error': 'Private keys must not be uploaded.'}, status=400)
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid JWK public key.'}, status=400)

    user_profile = get_or_create_profile(request.user)
    user_profile.public_key = public_key
    user_profile.save(update_fields=['public_key', 'updated_at'])
    return JsonResponse({'success': True})


# CREATE GROUP CHAT (with optional description and avatar)
@login_required
def create_group(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    if request.content_type and 'multipart/form-data' in request.content_type:
        data = request.POST
        avatar_file = request.FILES.get('avatar')
    else:
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, TypeError):
            data = request.POST
        avatar_file = request.FILES.get('avatar')

    name = (data.get('name') or '').strip()[:120]
    description = (data.get('description') or '').strip()[:255]
    member_ids = data.get('member_ids') or []
    if isinstance(member_ids, str):
        member_ids = [m for m in member_ids.split(',') if m.strip()]

    if not name:
        return JsonResponse({'success': False, 'error': 'Group name is required.'}, status=400)

    if avatar_file:
        img_err = validate_image_file(avatar_file)
        if img_err:
            return JsonResponse({'success': False, 'error': img_err}, status=400)

    group = ChatGroup.objects.create(
        name=name,
        description=description,
        creator=request.user,
        avatar=avatar_file if avatar_file else None,
        invite_code=secrets.token_urlsafe(12),
    )
    group.members.add(request.user)
    GroupMembership.objects.create(group=group, user=request.user, role='owner')

    valid_members = list(User.objects.filter(id__in=member_ids).exclude(id=request.user.id))
    if valid_members:
        group.members.add(*valid_members)
        for m in valid_members:
            GroupMembership.objects.get_or_create(group=group, user=m, defaults={'role': 'member'})

    GroupActivityLog.objects.create(
        group=group,
        actor=request.user,
        action=f"{request.user.username} created the group '{group.name}'"
    )

    return JsonResponse({
        'success': True,
        'group_id': group.id,
        'name': group.name,
        'url': f'/?group={group.id}',
    })


# ADD MEMBER / LEAVE GROUP
@login_required
def update_group_members(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        data = request.POST

    group_id = data.get('group_id')
    action = data.get('action')
    group = get_object_or_404(
        ChatGroup.objects.filter(members=request.user),
        id=group_id
    )

    if action == 'leave':
        group.members.remove(request.user)
        return JsonResponse({'success': True, 'left': True, 'redirect': '/'})

    if action == 'add':
        member_id = data.get('user_id')
        new_member = get_object_or_404(User, id=member_id)
        group.members.add(new_member)
        return JsonResponse({
            'success': True,
            'username': new_member.username,
            'member_count': group.members.count(),
        })

    return JsonResponse({'success': False, 'error': 'Unknown action.'}, status=400)


# BULK MESSAGE DELETE (for me or for everyone)
@login_required
def bulk_delete(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    message_ids = [int(i) for i in (data.get('message_ids') or []) if str(i).isdigit()]
    mode = data.get('mode', 'for_me')  # 'for_me' | 'for_everyone'
    chat_type = data.get('chat_type', 'direct')  # 'direct' | 'group'
    group_id = data.get('group_id')
    peer_id = data.get('user_id')

    if not message_ids:
        return JsonResponse({'success': False, 'error': 'No messages selected.'}, status=400)

    deleted_ids = []
    if chat_type == 'group' and group_id:
        group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=group_id)
        qs = GroupMessage.objects.filter(
            id__in=message_ids, group=group, sender=request.user, is_deleted_for_everyone=False
        )
        for msg in qs:
            if msg.image:
                msg.image.delete(save=False)
            if msg.file:
                msg.file.delete(save=False)
            if msg.voice_message:
                msg.voice_message.delete(save=False)
            msg.message = ''
            msg.file_name = ''
            msg.is_deleted_for_everyone = True
            msg.save(update_fields=[
                'message', 'image', 'file', 'file_name', 'voice_message', 'is_deleted_for_everyone'
            ])
            deleted_ids.append(msg.id)
            broadcast_event(get_group_room_name(group.id), {
                'type': 'message_deleted',
                'message_id': msg.id,
            })
        return JsonResponse({'success': True, 'mode': 'for_everyone', 'deleted_ids': deleted_ids})

    # 1-to-1 chat
    if mode == 'for_everyone':
        qs = Message.objects.filter(
            id__in=message_ids, sender=request.user, is_deleted_for_everyone=False
        )
        if peer_id and str(peer_id).isdigit():
            qs = qs.filter(receiver_id=int(peer_id))
        for msg in qs:
            if msg.image:
                msg.image.delete(save=False)
            if msg.file:
                msg.file.delete(save=False)
            if msg.voice_message:
                msg.voice_message.delete(save=False)
            msg.message = ''
            msg.file_name = ''
            msg.is_encrypted = False
            msg.is_deleted_for_everyone = True
            msg.save(update_fields=[
                'message', 'image', 'file', 'file_name', 'voice_message',
                'is_encrypted', 'is_deleted_for_everyone'
            ])
            deleted_ids.append(msg.id)
            broadcast_event(get_direct_room_group(msg.sender_id, msg.receiver_id), {
                'type': 'message_deleted',
                'message_id': msg.id,
            })
        return JsonResponse({'success': True, 'mode': 'for_everyone', 'deleted_ids': deleted_ids})

    qs = Message.objects.filter(
        Q(sender=request.user) | Q(receiver=request.user),
        id__in=message_ids,
    )
    for msg in qs:
        MessageDeletion.objects.get_or_create(message=msg, user=request.user)
        deleted_ids.append(msg.id)
    return JsonResponse({'success': True, 'mode': 'for_me', 'deleted_ids': deleted_ids})


# BULK MESSAGE FORWARD
@login_required
def bulk_forward(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    source_type = data.get('source_type', 'direct')
    raw_ids = [int(i) for i in (data.get('message_ids') or []) if str(i).isdigit()]
    overrides = data.get('plaintext_overrides') or {}
    target_user_id = data.get('target_user_id')
    target_group_id = data.get('target_group_id')

    if not raw_ids:
        return JsonResponse({'success': False, 'error': 'No messages selected.'}, status=400)

    def copy_field_file(field):
        if not field:
            return None
        try:
            field.open('rb')
            content = field.read()
            field.close()
            return ContentFile(content, name=os.path.basename(field.name))
        except Exception:
            return None

    if source_type == 'group':
        sources = list(
            GroupMessage.objects.select_related('sender')
            .filter(id__in=raw_ids, group__members=request.user, is_deleted_for_everyone=False)
            .order_by('timestamp', 'id')
        )
    else:
        sources = list(
            Message.objects.select_related('sender')
            .filter(
                Q(sender=request.user) | Q(receiver=request.user),
                id__in=raw_ids,
                is_deleted_for_everyone=False,
            )
            .order_by('timestamp', 'id')
        )

    if not sources:
        return JsonResponse({'success': False, 'error': 'No valid messages found.'}, status=404)

    target_group = None
    target_user = None
    if target_group_id:
        target_group = get_object_or_404(
            ChatGroup.objects.filter(members=request.user), id=target_group_id
        )
    elif target_user_id:
        target_user = get_object_or_404(
            User.objects.exclude(id=request.user.id), id=target_user_id
        )
        if is_blocked_between(request.user, target_user):
            return JsonResponse({'success': False, 'error': 'Cannot forward to a blocked user.'}, status=403)
    else:
        return JsonResponse({'success': False, 'error': 'Please choose a recipient.'}, status=400)

    forwarded_count = 0
    for src in sources:
        override = overrides.get(str(src.id))
        if getattr(src, 'is_encrypted', False) and not isinstance(override, str):
            continue
        text_to_send = override if isinstance(override, str) else src.message
        new_img = copy_field_file(src.image)
        new_file = copy_field_file(src.file)
        new_voice = copy_field_file(src.voice_message)
        if target_group:
            nm = GroupMessage.objects.create(
                group=target_group,
                sender=request.user,
                message=text_to_send,
                image=new_img,
                file=new_file,
                file_name=src.file_name or '',
                voice_message=new_voice,
                forwarded_from=src.sender,
            )
            broadcast_event(get_group_room_name(target_group.id), {
                'type': 'group_chat_message',
                'message': nm.message,
                'username': request.user.username,
                'message_id': nm.id,
                'image_url': nm.image.url if nm.image else None,
                'file_url': nm.file.url if nm.file else None,
                'file_name': nm.file_name,
                'voice_url': nm.voice_message.url if nm.voice_message else None,
                'forwarded_from': src.sender.username,
            })
        else:
            nm = Message.objects.create(
                sender=request.user,
                receiver=target_user,
                message=text_to_send,
                image=new_img,
                file=new_file,
                file_name=src.file_name or '',
                voice_message=new_voice,
                forwarded_from=src.sender,
            )
            broadcast_event(get_direct_room_group(request.user.id, target_user.id), {
                'type': 'chat_message',
                'message': nm.message,
                'username': request.user.username,
                'message_id': nm.id,
                'image_url': nm.image.url if nm.image else None,
                'file_url': nm.file.url if nm.file else None,
                'file_name': nm.file_name,
                'voice_url': nm.voice_message.url if nm.voice_message else None,
                'forwarded_from': src.sender.username,
                'is_encrypted': False,
            })
        forwarded_count += 1

    return JsonResponse({'success': True, 'count': forwarded_count})


# BOOKMARK / UNBOOKMARK MESSAGE
@login_required
def toggle_bookmark(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    chat_type = data.get('chat_type', 'direct')
    message_id = data.get('message_id')
    if not str(message_id).isdigit():
        return JsonResponse({'success': False, 'error': 'Invalid message ID.'}, status=400)
    mid = int(message_id)

    if chat_type == 'group':
        msg = get_object_or_404(
            GroupMessage.objects.filter(group__members=request.user), id=mid
        )
        existing = MessageBookmark.objects.filter(user=request.user, group_message=msg).first()
        if existing:
            existing.delete()
            return JsonResponse({'success': True, 'is_bookmarked': False})
        MessageBookmark.objects.create(user=request.user, group_message=msg)
        return JsonResponse({'success': True, 'is_bookmarked': True})

    msg = get_object_or_404(
        Message.objects.filter(Q(sender=request.user) | Q(receiver=request.user)), id=mid
    )
    existing = MessageBookmark.objects.filter(user=request.user, message=msg).first()
    if existing:
        existing.delete()
        return JsonResponse({'success': True, 'is_bookmarked': False})
    MessageBookmark.objects.create(user=request.user, message=msg)
    return JsonResponse({'success': True, 'is_bookmarked': True})


# LIST ALL BOOKMARKED MESSAGES
@login_required
def list_bookmarks(request):
    bookmarks = (
        MessageBookmark.objects.filter(user=request.user)
        .select_related(
            'message', 'message__sender', 'message__receiver',
            'group_message', 'group_message__sender', 'group_message__group'
        )
        .order_by('-created_at')[:100]
    )
    items = []
    for b in bookmarks:
        if b.message and not b.message.is_deleted_for_everyone:
            m = b.message
            peer_id = m.receiver_id if m.sender_id == request.user.id else m.sender_id
            items.append({
                'chat_type': 'direct',
                'message_id': m.id,
                'url': f'/?user={peer_id}#msg-{m.id}',
                'sender': m.sender.username,
                'context': m.receiver.username if m.sender_id == request.user.id else m.sender.username,
                'snippet': '🔒 Encrypted message' if m.is_encrypted else (
                    m.message[:140] or (f'📄 {m.file_name}' if m.file else ('📷 Image' if m.image else ('🎤 Voice message' if m.voice_message else '')))
                ),
                'timestamp': m.timestamp.strftime('%d %b %Y, %I:%M %p'),
            })
        elif b.group_message and not b.group_message.is_deleted_for_everyone:
            gm = b.group_message
            items.append({
                'chat_type': 'group',
                'message_id': gm.id,
                'url': f'/?group={gm.group_id}#msg-{gm.id}',
                'sender': gm.sender.username,
                'context': f'# {gm.group.name}',
                'snippet': gm.message[:140] or (f'📄 {gm.file_name}' if gm.file else ('📷 Image' if gm.image else ('🎤 Voice message' if gm.voice_message else ''))),
                'timestamp': gm.timestamp.strftime('%d %b %Y, %I:%M %p'),
            })
    return JsonResponse({'bookmarks': items})


# GET EDIT HISTORY FOR A MESSAGE
@login_required
def get_edit_history(request):
    chat_type = request.GET.get('chat_type', 'direct')
    message_id = request.GET.get('message_id', '')
    if not str(message_id).isdigit():
        return JsonResponse({'success': False, 'error': 'Invalid message ID.'}, status=400)
    mid = int(message_id)

    if chat_type == 'group':
        msg = get_object_or_404(
            GroupMessage.objects.filter(group__members=request.user), id=mid
        )
        rows = [
            {
                'previous_text': h.previous_text,
                'is_encrypted': False,
                'edited_at': h.edited_at.strftime('%d %b %Y, %I:%M:%S %p'),
            }
            for h in msg.edit_history.all()
        ]
        return JsonResponse({'success': True, 'current_text': msg.message, 'history': rows})

    msg = get_object_or_404(
        Message.objects.filter(Q(sender=request.user) | Q(receiver=request.user)), id=mid
    )
    rows = [
        {
            'previous_text': h.previous_text,
            'is_encrypted': h.is_encrypted,
            'edited_at': h.edited_at.strftime('%d %b %Y, %I:%M:%S %p'),
        }
        for h in msg.edit_history.all()
    ]
    return JsonResponse({
        'success': True,
        'current_text': msg.message,
        'current_encrypted': msg.is_encrypted,
        'history': rows,
    })


# UNDO ACTION (restore delete_for_me, restore deleted text for everyone, or unsend)
@login_required
def undo_action(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    action = data.get('action')  # 'restore_for_me' | 'restore_for_everyone' | 'unsend'
    chat_type = data.get('chat_type', 'direct')
    message_id = data.get('message_id')
    restore_text = data.get('restore_text')
    if not str(message_id).isdigit():
        return JsonResponse({'success': False, 'error': 'Invalid message ID.'}, status=400)
    mid = int(message_id)

    if action == 'restore_for_me' and chat_type == 'direct':
        MessageDeletion.objects.filter(message_id=mid, user=request.user).delete()
        return JsonResponse({'success': True, 'action': 'restore_for_me', 'message_id': mid})

    if action == 'restore_for_everyone' and isinstance(restore_text, str) and restore_text.strip():
        if chat_type == 'group':
            msg = GroupMessage.objects.filter(id=mid, sender=request.user, is_deleted_for_everyone=True).first()
            if msg:
                msg.message = restore_text
                msg.is_deleted_for_everyone = False
                msg.save(update_fields=['message', 'is_deleted_for_everyone'])
                return JsonResponse({'success': True, 'action': 'restore_for_everyone', 'message_id': mid})
        else:
            msg = Message.objects.filter(id=mid, sender=request.user, is_deleted_for_everyone=True).first()
            if msg:
                msg.message = restore_text
                msg.is_deleted_for_everyone = False
                msg.save(update_fields=['message', 'is_deleted_for_everyone'])
                return JsonResponse({'success': True, 'action': 'restore_for_everyone', 'message_id': mid})

    if action == 'unsend':
        if chat_type == 'group':
            msg = GroupMessage.objects.filter(id=mid, sender=request.user, is_deleted_for_everyone=False).first()
            if msg:
                msg.message = ''
                msg.is_deleted_for_everyone = True
                msg.save(update_fields=['message', 'is_deleted_for_everyone'])
                broadcast_event(get_group_room_name(msg.group_id), {
                    'type': 'message_deleted', 'message_id': msg.id
                })
                return JsonResponse({'success': True, 'action': 'unsend', 'message_id': mid})
        else:
            msg = Message.objects.filter(id=mid, sender=request.user, is_deleted_for_everyone=False).first()
            if msg:
                msg.message = ''
                msg.is_deleted_for_everyone = True
                msg.save(update_fields=['message', 'is_deleted_for_everyone'])
                broadcast_event(get_direct_room_group(msg.sender_id, msg.receiver_id), {
                    'type': 'message_deleted', 'message_id': msg.id
                })
                return JsonResponse({'success': True, 'action': 'unsend', 'message_id': mid})

    return JsonResponse({'success': False, 'error': 'Could not undo this action.'}, status=400)


# SCHEDULE MESSAGE
@login_required
def schedule_message(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    text = (data.get('message') or '').strip()
    send_at_raw = (data.get('send_at') or '').strip()
    user_id = data.get('user_id')
    group_id = data.get('group_id')

    if not text or not send_at_raw:
        return JsonResponse({'success': False, 'error': 'Message text and date/time are required.'}, status=400)

    dt = parse_datetime(send_at_raw)
    if dt is None:
        return JsonResponse({'success': False, 'error': 'Invalid date/time format.'}, status=400)
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    if dt <= timezone.now():
        return JsonResponse({'success': False, 'error': 'Scheduled time must be in the future.'}, status=400)

    if group_id:
        group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=group_id)
        sm = ScheduledMessage.objects.create(sender=request.user, group=group, message=text, send_at=dt)
    elif user_id:
        receiver = get_object_or_404(User.objects.exclude(id=request.user.id), id=user_id)
        if is_blocked_between(request.user, receiver):
            return JsonResponse({'success': False, 'error': 'Cannot schedule message to a blocked user.'}, status=403)
        sm = ScheduledMessage.objects.create(sender=request.user, receiver=receiver, message=text, send_at=dt)
    else:
        return JsonResponse({'success': False, 'error': 'Missing recipient.'}, status=400)

    return JsonResponse({
        'success': True,
        'id': sm.id,
        'message': sm.message,
        'send_at': timezone.localtime(sm.send_at).strftime('%d %b %Y, %I:%M %p'),
    })


# LIST PENDING SCHEDULED MESSAGES
@login_required
def list_scheduled_messages(request):
    user_id = (request.GET.get('user_id') or '').strip()
    group_id = (request.GET.get('group_id') or '').strip()
    qs = ScheduledMessage.objects.filter(
        sender=request.user, is_sent=False, is_cancelled=False
    )
    if group_id.isdigit():
        qs = qs.filter(group_id=int(group_id))
    elif user_id.isdigit():
        qs = qs.filter(receiver_id=int(user_id))
    return JsonResponse({
        'scheduled': [
            {
                'id': s.id,
                'message': s.message[:140],
                'send_at': timezone.localtime(s.send_at).strftime('%d %b %Y, %I:%M %p'),
            }
            for s in qs
        ]
    })


# CANCEL SCHEDULED MESSAGE
@login_required
def cancel_scheduled_message(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    sid = data.get('scheduled_id')
    updated = ScheduledMessage.objects.filter(
        id=sid, sender=request.user, is_sent=False, is_cancelled=False
    ).update(is_cancelled=True)
    return JsonResponse({'success': updated > 0})


# DELIVER DUE SCHEDULED MESSAGES (polled by client every 15s)
@login_required
def process_scheduled_messages(request):
    now = timezone.now()
    delivered = 0
    with transaction.atomic():
        due = list(
            ScheduledMessage.objects.select_for_update()
            .filter(is_sent=False, is_cancelled=False, send_at__lte=now)
            .filter(Q(sender=request.user) | Q(receiver=request.user) | Q(group__members=request.user))
            .distinct()
        )
        for s in due:
            if s.group_id:
                gm = GroupMessage.objects.create(
                    group_id=s.group_id, sender_id=s.sender_id, message=s.message
                )
                broadcast_event(get_group_room_name(s.group_id), {
                    'type': 'group_chat_message',
                    'message': gm.message,
                    'username': s.sender.username,
                    'message_id': gm.id,
                })
            elif s.receiver_id:
                if is_blocked_between(s.sender, s.receiver):
                    s.is_cancelled = True
                    s.save(update_fields=['is_cancelled'])
                    continue
                m = Message.objects.create(
                    sender_id=s.sender_id, receiver_id=s.receiver_id, message=s.message
                )
                broadcast_event(get_direct_room_group(s.sender_id, s.receiver_id), {
                    'type': 'chat_message',
                    'message': m.message,
                    'username': s.sender.username,
                    'message_id': m.id,
                    'is_encrypted': False,
                })
            s.is_sent = True
            s.save(update_fields=['is_sent'])
            delivered += 1
    return JsonResponse({'success': True, 'delivered': delivered})


# SAVE DRAFT MESSAGE (per user per chat or group)
@login_required
def save_draft(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    content = (data.get('content') or '')[:4000]
    user_id = data.get('user_id')
    group_id = data.get('group_id')

    if group_id and str(group_id).isdigit():
        group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=int(group_id))
        if content.strip():
            draft, _ = MessageDraft.objects.update_or_create(
                user=request.user, group=group, receiver=None, defaults={'content': content}
            )
        else:
            MessageDraft.objects.filter(user=request.user, group=group).delete()
        return JsonResponse({'success': True})

    if user_id and str(user_id).isdigit():
        receiver = get_object_or_404(User.objects.exclude(id=request.user.id), id=int(user_id))
        if content.strip():
            MessageDraft.objects.update_or_create(
                user=request.user, receiver=receiver, group=None, defaults={'content': content}
            )
        else:
            MessageDraft.objects.filter(user=request.user, receiver=receiver).delete()
        return JsonResponse({'success': True})

    return JsonResponse({'success': False, 'error': 'Missing chat target.'}, status=400)


def _get_or_create_chat_pref(user, peer_id=None, group_id=None):
    if group_id and str(group_id).isdigit():
        group = get_object_or_404(ChatGroup.objects.filter(members=user), id=int(group_id))
        pref, _ = ChatPreference.objects.get_or_create(user=user, group=group, peer=None)
        return pref, None, group
    if peer_id and str(peer_id).isdigit():
        peer = get_object_or_404(User.objects.exclude(id=user.id), id=int(peer_id))
        pref, _ = ChatPreference.objects.get_or_create(user=user, peer=peer, group=None)
        return pref, peer, None
    return None, None, None


# 16–21, 25. UPDATE CHAT PREFERENCE (category, label, favorite, lock, hide/unhide, archive)
@login_required
def update_chat_preference(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    pref, peer, group = _get_or_create_chat_pref(
        request.user, data.get('user_id'), data.get('group_id')
    )
    if pref is None:
        return JsonResponse({'success': False, 'error': 'Missing chat target.'}, status=400)

    if 'category' in data:
        cat = (data.get('category') or 'General').strip()[:50]
        pref.category = cat or 'General'
    if 'custom_label' in data:
        pref.custom_label = (data.get('custom_label') or '').strip()[:40]
    if 'label_color' in data:
        color = (data.get('label_color') or '#2563eb').strip()[:20]
        if color.startswith('#') and len(color) in (4, 7):
            pref.label_color = color
    if 'is_favorite' in data:
        pref.is_favorite = bool(data['is_favorite'])
    if 'is_hidden' in data:
        pref.is_hidden = bool(data['is_hidden'])
    if 'is_archived' in data:
        pref.is_archived = bool(data['is_archived'])

    chat_key = f'group:{group.id}' if group else f'user:{peer.id}'
    if data.get('lock_action') == 'set_pin':
        pin = (data.get('pin') or '').strip()
        if len(pin) < 4 or len(pin) > 12:
            return JsonResponse({'success': False, 'error': 'PIN must be 4 to 12 characters.'}, status=400)
        pref.is_locked = True
        pref.lock_pin_hash = make_password(pin)
        unlocked = set(request.session.get('unlocked_chats', []))
        unlocked.discard(chat_key)
        request.session['unlocked_chats'] = list(unlocked)
    elif data.get('lock_action') == 'remove_lock':
        pref.is_locked = False
        pref.lock_pin_hash = ''
        unlocked = set(request.session.get('unlocked_chats', []))
        unlocked.discard(chat_key)
        request.session['unlocked_chats'] = list(unlocked)
    elif data.get('lock_action') == 'relock':
        unlocked = set(request.session.get('unlocked_chats', []))
        unlocked.discard(chat_key)
        request.session['unlocked_chats'] = list(unlocked)

    pref.save()
    return JsonResponse({
        'success': True,
        'category': pref.category,
        'custom_label': pref.custom_label,
        'label_color': pref.label_color,
        'is_favorite': pref.is_favorite,
        'is_hidden': pref.is_hidden,
        'is_archived': pref.is_archived,
        'is_locked': pref.is_locked,
    })


# 19. UNLOCK LOCKED CHAT WITH PIN
@login_required
def unlock_chat(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    pref, peer, group = _get_or_create_chat_pref(
        request.user, data.get('user_id'), data.get('group_id')
    )
    if pref is None:
        return JsonResponse({'success': False, 'error': 'Chat not found.'}, status=404)
    pin = (data.get('pin') or '').strip()
    if not pref.is_locked or not pref.lock_pin_hash or check_password(pin, pref.lock_pin_hash):
        chat_key = f'group:{group.id}' if group else f'user:{peer.id}'
        unlocked = set(request.session.get('unlocked_chats', []))
        unlocked.add(chat_key)
        request.session['unlocked_chats'] = list(unlocked)
        return JsonResponse({'success': True})
    return JsonResponse({'success': False, 'error': 'Incorrect PIN.'}, status=403)


# 22–24. SAVE USER APPEARANCE (Theme, Chat Background, Font Size)
@login_required
def save_appearance(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    app, _ = UserAppearance.objects.get_or_create(user=request.user)
    allowed_themes = {'light', 'dark', 'ocean', 'forest', 'sunset', 'midnight'}
    allowed_sizes = {'small', 'medium', 'large', 'xlarge'}

    theme = (data.get('theme') or app.theme).strip()
    font_size = (data.get('font_size') or app.font_size).strip()
    chat_bg = (data.get('chat_bg') or app.chat_bg).strip()[:255]

    if theme in allowed_themes:
        app.theme = theme
    if font_size in allowed_sizes:
        app.font_size = font_size
    if chat_bg and all(ch not in chat_bg for ch in (';', '"', "'", '<', '>')):
        app.chat_bg = chat_bg
    app.save()
    return JsonResponse({
        'success': True,
        'theme': app.theme,
        'chat_bg': app.chat_bg,
        'font_size': app.font_size,
    })


def _serialize_user_export(user, peer_id=None, group_id=None):
    direct_qs = Message.objects.filter(
        Q(sender=user) | Q(receiver=user),
        is_deleted_for_everyone=False,
    ).exclude(deletions__user=user).select_related('sender', 'receiver').order_by('timestamp', 'id')

    group_qs = GroupMessage.objects.filter(
        group__members=user,
        is_deleted_for_everyone=False,
    ).select_related('sender', 'group').order_by('timestamp', 'id')

    if peer_id and str(peer_id).isdigit():
        pid = int(peer_id)
        direct_qs = direct_qs.filter(Q(sender_id=pid) | Q(receiver_id=pid))
        group_qs = group_qs.none()
    elif group_id and str(group_id).isdigit():
        gid = int(group_id)
        group_qs = group_qs.filter(group_id=gid)
        direct_qs = direct_qs.none()

    direct_msgs = [
        {
            'sender': m.sender.username,
            'receiver': m.receiver.username,
            'message': m.message,
            'file_name': m.file_name or '',
            'has_image': bool(m.image),
            'has_voice': bool(m.voice_message),
            'is_edited': m.is_edited,
            'is_encrypted': m.is_encrypted,
            'timestamp': m.timestamp.isoformat(),
        }
        for m in direct_qs
    ]
    group_msgs = [
        {
            'group': gm.group.name,
            'group_id': gm.group_id,
            'sender': gm.sender.username,
            'message': gm.message,
            'file_name': gm.file_name or '',
            'has_image': bool(gm.image),
            'has_voice': bool(gm.voice_message),
            'is_edited': gm.is_edited,
            'timestamp': gm.timestamp.isoformat(),
        }
        for gm in group_qs
    ]
    prefs = [
        {
            'peer': p.peer.username if p.peer else None,
            'group': p.group.name if p.group else None,
            'category': p.category,
            'custom_label': p.custom_label,
            'label_color': p.label_color,
            'is_favorite': p.is_favorite,
            'is_hidden': p.is_hidden,
            'is_archived': p.is_archived,
        }
        for p in ChatPreference.objects.filter(user=user).select_related('peer', 'group')
    ]
    app = UserAppearance.objects.filter(user=user).first()
    return {
        'version': 1,
        'exported_by': user.username,
        'exported_at': timezone.now().isoformat(),
        'direct_messages': direct_msgs,
        'group_messages': group_msgs,
        'preferences': prefs,
        'appearance': {
            'theme': app.theme if app else 'light',
            'chat_bg': app.chat_bg if app else '#f8fafc',
            'font_size': app.font_size if app else 'medium',
        },
    }


# 26. CHAT EXPORT (JSON or TXT)
@login_required
def export_chat(request):
    fmt = (request.GET.get('format') or 'json').lower()
    peer_id = request.GET.get('user_id')
    group_id = request.GET.get('group_id')
    payload = _serialize_user_export(request.user, peer_id, group_id)

    base_name = 'cloudchat_export'
    if peer_id and str(peer_id).isdigit():
        base_name = f'chat_user_{peer_id}'
    elif group_id and str(group_id).isdigit():
        base_name = f'chat_group_{group_id}'

    if fmt == 'txt':
        lines = [f"CloudChat Export — {request.user.username}", "=" * 40]
        for m in payload['direct_messages']:
            body = m['message'] or (f"[File: {m['file_name']}]" if m['file_name'] else ('[Image]' if m['has_image'] else ('[Voice]' if m['has_voice'] else '')))
            lines.append(f"[{m['timestamp']}] {m['sender']} -> {m['receiver']}: {body}")
        for gm in payload['group_messages']:
            body = gm['message'] or (f"[File: {gm['file_name']}]" if gm['file_name'] else ('[Image]' if gm['has_image'] else ('[Voice]' if gm['has_voice'] else '')))
            lines.append(f"[{gm['timestamp']}] [{gm['group']}] {gm['sender']}: {body}")
        resp = HttpResponse('\n'.join(lines), content_type='text/plain; charset=utf-8')
        resp['Content-Disposition'] = f'attachment; filename="{base_name}.txt"'
        return resp

    resp = HttpResponse(
        json.dumps(payload, indent=2, ensure_ascii=False),
        content_type='application/json; charset=utf-8',
    )
    resp['Content-Disposition'] = f'attachment; filename="{base_name}.json"'
    return resp


def _import_payload_for_user(user, payload):
    imported = 0
    restored_deletions = 0

    for item in (payload.get('direct_messages') or []):
        sender_name = item.get('sender')
        receiver_name = item.get('receiver')
        text = item.get('message') or ''
        if not text:
            continue
        sender = User.objects.filter(username=sender_name).first()
        receiver = User.objects.filter(username=receiver_name).first()
        if not sender or not receiver:
            continue
        if user.id not in (sender.id, receiver.id):
            continue
        ts = parse_datetime(item.get('timestamp') or '')
        existing = Message.objects.filter(sender=sender, receiver=receiver, message=text)
        if ts:
            existing = existing.filter(timestamp=ts)
        found = existing.first()
        if found:
            deleted = MessageDeletion.objects.filter(message=found, user=user).delete()[0]
            if deleted:
                restored_deletions += deleted
        else:
            msg = Message.objects.create(
                sender=sender,
                receiver=receiver,
                message=text,
                is_edited=bool(item.get('is_edited', False)),
                is_encrypted=bool(item.get('is_encrypted', False)),
            )
            if ts:
                Message.objects.filter(id=msg.id).update(timestamp=ts)
            imported += 1

    for gitem in (payload.get('group_messages') or []):
        text = gitem.get('message') or ''
        if not text:
            continue
        sender = User.objects.filter(username=gitem.get('sender')).first()
        grp = None
        if gitem.get('group_id'):
            grp = ChatGroup.objects.filter(id=gitem['group_id'], members=user).first()
        if not grp and gitem.get('group'):
            grp = ChatGroup.objects.filter(name=gitem['group'], members=user).first()
        if not sender or not grp:
            continue
        ts = parse_datetime(gitem.get('timestamp') or '')
        existing = GroupMessage.objects.filter(group=grp, sender=sender, message=text)
        if ts:
            existing = existing.filter(timestamp=ts)
        if not existing.exists():
            gm = GroupMessage.objects.create(
                group=grp, sender=sender, message=text, is_edited=bool(gitem.get('is_edited', False))
            )
            if ts:
                GroupMessage.objects.filter(id=gm.id).update(timestamp=ts)
            imported += 1

    for pitem in (payload.get('preferences') or []):
        peer = User.objects.filter(username=pitem.get('peer')).first() if pitem.get('peer') else None
        grp = ChatGroup.objects.filter(name=pitem.get('group'), members=user).first() if pitem.get('group') else None
        if not peer and not grp:
            continue
        pref, _ = ChatPreference.objects.get_or_create(user=user, peer=peer, group=grp)
        pref.category = (pitem.get('category') or 'General')[:50]
        pref.custom_label = (pitem.get('custom_label') or '')[:40]
        pref.label_color = (pitem.get('label_color') or '#2563eb')[:20]
        pref.is_favorite = bool(pitem.get('is_favorite', False))
        pref.is_hidden = bool(pitem.get('is_hidden', False))
        pref.is_archived = bool(pitem.get('is_archived', False))
        pref.save()

    app_data = payload.get('appearance')
    if isinstance(app_data, dict):
        app, _ = UserAppearance.objects.get_or_create(user=user)
        if app_data.get('theme') in {'light', 'dark', 'ocean', 'forest', 'sunset', 'midnight'}:
            app.theme = app_data['theme']
        if app_data.get('font_size') in {'small', 'medium', 'large', 'xlarge'}:
            app.font_size = app_data['font_size']
        if app_data.get('chat_bg'):
            app.chat_bg = str(app_data['chat_bg'])[:255]
        app.save()

    return imported, restored_deletions


# 27. CHAT IMPORT (upload exported JSON file)
@login_required
def import_chat(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    uploaded = request.FILES.get('file')
    if not uploaded:
        return JsonResponse({'success': False, 'error': 'Please choose a JSON export file.'}, status=400)
    if uploaded.size > 10 * 1024 * 1024:
        return JsonResponse({'success': False, 'error': 'Import file must be below 10 MB.'}, status=400)
    try:
        payload = json.loads(uploaded.read().decode('utf-8'))
        if not isinstance(payload, dict):
            raise ValueError('Invalid format')
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid JSON backup/export file.'}, status=400)

    imported, restored = _import_payload_for_user(request.user, payload)
    return JsonResponse({'success': True, 'imported': imported, 'restored': restored})


# 28. CREATE CHAT BACKUP
@login_required
def create_backup(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        data = {}

    name = (data.get('name') or '').strip()[:120]
    if not name:
        name = f"Backup {timezone.localtime().strftime('%d %b %Y %I:%M %p')}"
    payload = _serialize_user_export(request.user)
    count = len(payload['direct_messages']) + len(payload['group_messages'])
    backup = ChatBackup.objects.create(
        user=request.user,
        name=name,
        payload_json=json.dumps(payload, ensure_ascii=False),
        message_count=count,
    )
    return JsonResponse({
        'success': True,
        'id': backup.id,
        'name': backup.name,
        'message_count': backup.message_count,
        'created_at': timezone.localtime(backup.created_at).strftime('%d %b %Y, %I:%M %p'),
    })


# LIST BACKUPS
@login_required
def list_backups(request):
    backups = ChatBackup.objects.filter(user=request.user).order_by('-created_at')[:30]
    return JsonResponse({
        'backups': [
            {
                'id': b.id,
                'name': b.name,
                'message_count': b.message_count,
                'created_at': timezone.localtime(b.created_at).strftime('%d %b %Y, %I:%M %p'),
            }
            for b in backups
        ]
    })


# 29. RESTORE BACKUP
@login_required
def restore_backup(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    backup = get_object_or_404(ChatBackup, id=data.get('backup_id'), user=request.user)
    payload = json.loads(backup.payload_json)
    imported, restored = _import_payload_for_user(request.user, payload)
    return JsonResponse({'success': True, 'imported': imported, 'restored': restored})


# DOWNLOAD BACKUP FILE
@login_required
def download_backup(request, backup_id):
    backup = get_object_or_404(ChatBackup, id=backup_id, user=request.user)
    resp = HttpResponse(backup.payload_json, content_type='application/json; charset=utf-8')
    resp['Content-Disposition'] = f'attachment; filename="cloudchat_backup_{backup.id}.json"'
    return resp


# DELETE BACKUP
@login_required
def delete_backup(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    deleted = ChatBackup.objects.filter(id=data.get('backup_id'), user=request.user).delete()[0]
    return JsonResponse({'success': deleted > 0})


# 30. CLEAR CHAT HISTORY (clears 1-to-1 chat for current user safely)
@login_required
def clear_chat_history(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    user_id = data.get('user_id')
    if not user_id or not str(user_id).isdigit():
        return JsonResponse({'success': False, 'error': 'Clear chat history is supported for 1-to-1 chats.'}, status=400)

    peer = get_object_or_404(User.objects.exclude(id=request.user.id), id=int(user_id))
    msgs = Message.objects.filter(
        Q(sender=request.user, receiver=peer) |
        Q(sender=peer, receiver=request.user)
    ).exclude(deletions__user=request.user)
    cleared = 0
    for m in msgs:
        MessageDeletion.objects.get_or_create(message=m, user=request.user)
        cleared += 1
    return JsonResponse({'success': True, 'cleared': cleared})


def _get_group_role(group, user):
    ms, _ = GroupMembership.objects.get_or_create(
        group=group,
        user=user,
        defaults={'role': 'owner' if group.creator_id == user.id else 'member'}
    )
    if group.creator_id == user.id and ms.role != 'owner':
        ms.role = 'owner'
        ms.save(update_fields=['role'])
    return ms.role


def _log_group_activity(group, actor, text):
    GroupActivityLog.objects.create(group=group, actor=actor, action=text[:255])


# 47, 48, 51. UPDATE GROUP INFO, AVATAR & ADMIN PERMISSIONS
@login_required
def update_group_info(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    if request.content_type and 'multipart/form-data' in request.content_type:
        data = request.POST
    else:
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, TypeError):
            data = request.POST

    group_id = data.get('group_id')
    group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=group_id)
    role = _get_group_role(group, request.user)
    is_admin = role in ('owner', 'admin')

    if group.only_admins_can_edit_info and not is_admin:
        return JsonResponse({'success': False, 'error': 'Only admins can edit group info.'}, status=403)

    if data.get('remove_avatar') in ('1', 'true', True):
        if group.avatar:
            group.avatar.delete(save=False)
            group.avatar = None
        _log_group_activity(group, request.user, f"{request.user.username} removed the group picture")

    name = data.get('name')
    if isinstance(name, str) and name.strip():
        group.name = name.strip()[:120]

    if 'description' in data:
        group.description = (data.get('description') or '').strip()[:255]

    avatar_file = request.FILES.get('avatar')
    if avatar_file:
        img_err = validate_image_file(avatar_file)
        if img_err:
            return JsonResponse({'success': False, 'error': img_err}, status=400)
        if group.avatar:
            group.avatar.delete(save=False)
        group.avatar = avatar_file
        _log_group_activity(group, request.user, f"{request.user.username} updated the group picture")

    if is_admin:
        for field in ('require_approval', 'only_admins_can_post', 'only_admins_can_edit_info'):
            if field in data:
                val = data.get(field)
                setattr(group, field, val in (True, 'true', '1', 1))

    group.save()
    _log_group_activity(group, request.user, f"{request.user.username} updated group settings")

    return JsonResponse({
        'success': True,
        'name': group.name,
        'description': group.description,
        'avatar_url': group.avatar.url if group.avatar else '',
        'require_approval': group.require_approval,
        'only_admins_can_post': group.only_admins_can_post,
        'only_admins_can_edit_info': group.only_admins_can_edit_info,
    })


# 49. RESET GROUP INVITE LINK
@login_required
def reset_group_invite(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        data = request.POST
    group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=data.get('group_id'))
    role = _get_group_role(group, request.user)
    if role not in ('owner', 'admin'):
        return JsonResponse({'success': False, 'error': 'Only admins can reset the invite link.'}, status=403)
    group.invite_code = secrets.token_urlsafe(12)
    group.save(update_fields=['invite_code'])
    _log_group_activity(group, request.user, f"{request.user.username} reset the invite link")
    invite_url = request.build_absolute_uri(f'/join/{group.invite_code}/')
    return JsonResponse({'success': True, 'invite_code': group.invite_code, 'invite_url': invite_url})


# 49, 59. JOIN GROUP VIA INVITE LINK (supports approval/join requests)
@login_required
def join_group_by_invite(request, invite_code):
    group = get_object_or_404(ChatGroup, invite_code=invite_code)
    if group.members.filter(id=request.user.id).exists():
        return redirect(f'/?group={group.id}')

    if group.require_approval:
        jr, _ = GroupJoinRequest.objects.update_or_create(
            group=group, user=request.user, defaults={'status': 'pending'}
        )
        _log_group_activity(group, request.user, f"{request.user.username} requested to join the group")
        return render(request, 'chat/join_status.html', {
            'group': group,
            'status': 'pending',
            'message': 'Your join request has been sent to the group admins for approval.',
        })

    group.members.add(request.user)
    GroupMembership.objects.get_or_create(group=group, user=request.user, defaults={'role': 'member'})
    _log_group_activity(group, request.user, f"{request.user.username} joined via invite link")
    return redirect(f'/?group={group.id}')


# 59. LIST & HANDLE JOIN REQUESTS
@login_required
def list_join_requests(request):
    group_id = request.GET.get('group_id')
    group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=group_id)
    role = _get_group_role(group, request.user)
    if role not in ('owner', 'admin'):
        return JsonResponse({'success': False, 'error': 'Only admins can view join requests.'}, status=403)
    reqs = GroupJoinRequest.objects.filter(group=group, status='pending').select_related('user')
    return JsonResponse({
        'success': True,
        'requests': [
            {
                'id': r.id,
                'user_id': r.user_id,
                'username': r.user.username,
                'created_at': timezone.localtime(r.created_at).strftime('%d %b %Y, %I:%M %p'),
            }
            for r in reqs
        ]
    })


@login_required
def handle_join_request(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    jr = get_object_or_404(GroupJoinRequest, id=data.get('request_id'))
    group = jr.group
    if _get_group_role(group, request.user) not in ('owner', 'admin'):
        return JsonResponse({'success': False, 'error': 'Only admins can handle join requests.'}, status=403)
    decision = data.get('decision')
    if decision == 'approve':
        jr.status = 'approved'
        jr.save(update_fields=['status'])
        group.members.add(jr.user)
        GroupMembership.objects.get_or_create(group=group, user=jr.user, defaults={'role': 'member'})
        _log_group_activity(group, request.user, f"{request.user.username} approved {jr.user.username}'s join request")
    elif decision == 'reject':
        jr.status = 'rejected'
        jr.save(update_fields=['status'])
        _log_group_activity(group, request.user, f"{request.user.username} rejected {jr.user.username}'s join request")
    else:
        return JsonResponse({'success': False, 'error': 'Invalid decision.'}, status=400)
    return JsonResponse({'success': True, 'status': jr.status})


# 51, 52. SET MEMBER ROLE OR REMOVE MEMBER
@login_required
def set_member_role(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=data.get('group_id'))
    my_role = _get_group_role(group, request.user)
    if my_role not in ('owner', 'admin'):
        return JsonResponse({'success': False, 'error': 'Only owner or admin can manage roles.'}, status=403)

    target_user = get_object_or_404(User, id=data.get('user_id'))
    if target_user.id == group.creator_id:
        return JsonResponse({'success': False, 'error': 'The group owner cannot be modified.'}, status=400)

    action = data.get('action', 'set_role')
    if action == 'remove':
        group.members.remove(target_user)
        GroupMembership.objects.filter(group=group, user=target_user).delete()
        _log_group_activity(group, request.user, f"{request.user.username} removed {target_user.username}")
        return JsonResponse({'success': True, 'removed': True})

    new_role = data.get('role')
    if new_role not in ('admin', 'moderator', 'member'):
        return JsonResponse({'success': False, 'error': 'Invalid role.'}, status=400)
    if new_role == 'admin' and my_role != 'owner':
        return JsonResponse({'success': False, 'error': 'Only the owner can promote to admin.'}, status=403)

    ms, _ = GroupMembership.objects.get_or_create(group=group, user=target_user)
    ms.role = new_role
    ms.save(update_fields=['role'])
    _log_group_activity(group, request.user, f"{request.user.username} set {target_user.username} as {new_role}")
    return JsonResponse({'success': True, 'role': new_role})


# 57. PIN / UNPIN GROUP MESSAGE
@login_required
def toggle_pin_group_message(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    gm = get_object_or_404(
        GroupMessage.objects.filter(group__members=request.user, is_deleted_for_everyone=False),
        id=data.get('message_id')
    )
    role = _get_group_role(gm.group, request.user)
    if role not in ('owner', 'admin', 'moderator'):
        return JsonResponse({'success': False, 'error': 'Only admins or moderators can pin messages.'}, status=403)
    gm.is_pinned = not gm.is_pinned
    gm.pinned_by = request.user if gm.is_pinned else None
    gm.save(update_fields=['is_pinned', 'pinned_by'])
    _log_group_activity(
        gm.group, request.user,
        f"{request.user.username} {'pinned' if gm.is_pinned else 'unpinned'} a message"
    )
    broadcast_event(get_group_room_name(gm.group_id), {
        'type': 'group_message_pinned',
        'message_id': gm.id,
        'is_pinned': gm.is_pinned,
        'pinned_by': request.user.username if gm.is_pinned else '',
        'snippet': (gm.message or gm.file_name or ('Image' if gm.image else 'Message'))[:100],
    })
    return JsonResponse({'success': True, 'is_pinned': gm.is_pinned})


# 55. GROUP POLLS (create, list, vote, close)
def _serialize_poll(poll, current_user):
    votes_qs = list(poll.votes.all())
    total = len(votes_qs)
    my_vote = next((v.option_id for v in votes_qs if v.user_id == current_user.id), None)
    options = []
    for opt in poll.options.all():
        count = sum(1 for v in votes_qs if v.option_id == opt.id)
        options.append({
            'id': opt.id,
            'text': opt.text,
            'count': count,
            'percent': round((count / total) * 100) if total > 0 else 0,
        })
    return {
        'id': poll.id,
        'question': poll.question,
        'creator': poll.creator.username,
        'is_closed': poll.is_closed,
        'total_votes': total,
        'my_vote_option_id': my_vote,
        'options': options,
        'created_at': timezone.localtime(poll.created_at).strftime('%d %b %Y, %I:%M %p'),
    }


@login_required
def create_group_poll(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=data.get('group_id'))
    question = (data.get('question') or '').strip()[:255]
    raw_opts = [o.strip()[:160] for o in (data.get('options') or []) if isinstance(o, str) and o.strip()]
    if not question or len(raw_opts) < 2:
        return JsonResponse({'success': False, 'error': 'Question and at least 2 options are required.'}, status=400)
    poll = GroupPoll.objects.create(group=group, creator=request.user, question=question)
    for opt_text in raw_opts[:10]:
        GroupPollOption.objects.create(poll=poll, text=opt_text)
    _log_group_activity(group, request.user, f"{request.user.username} created poll '{question[:60]}'")
    return JsonResponse({'success': True, 'poll': _serialize_poll(poll, request.user)})


@login_required
def list_group_polls(request):
    group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=request.GET.get('group_id'))
    polls = GroupPoll.objects.filter(group=group).select_related('creator').prefetch_related('options', 'votes')
    return JsonResponse({'success': True, 'polls': [_serialize_poll(p, request.user) for p in polls]})


@login_required
def vote_group_poll(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    poll = get_object_or_404(GroupPoll.objects.filter(group__members=request.user), id=data.get('poll_id'))
    if poll.is_closed:
        return JsonResponse({'success': False, 'error': 'This poll is closed.'}, status=400)
    opt = get_object_or_404(GroupPollOption, id=data.get('option_id'), poll=poll)
    GroupPollVote.objects.update_or_create(poll=poll, user=request.user, defaults={'option': opt})
    return JsonResponse({'success': True, 'poll': _serialize_poll(poll, request.user)})


@login_required
def close_group_poll(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    poll = get_object_or_404(GroupPoll.objects.filter(group__members=request.user), id=data.get('poll_id'))
    role = _get_group_role(poll.group, request.user)
    if poll.creator_id != request.user.id and role not in ('owner', 'admin'):
        return JsonResponse({'success': False, 'error': 'Only poll creator or admin can close this poll.'}, status=403)
    poll.is_closed = True
    poll.save(update_fields=['is_closed'])
    _log_group_activity(poll.group, request.user, f"{request.user.username} closed poll '{poll.question[:60]}'")
    return JsonResponse({'success': True})


# 56. GROUP EVENTS (create, list, RSVP)
def _serialize_event(ev, current_user):
    rsvps = list(ev.rsvps.all())
    my_rsvp = next((r.status for r in rsvps if r.user_id == current_user.id), '')
    return {
        'id': ev.id,
        'title': ev.title,
        'description': ev.description,
        'location': ev.location,
        'creator': ev.creator.username,
        'event_time': timezone.localtime(ev.event_time).strftime('%d %b %Y, %I:%M %p'),
        'going_count': sum(1 for r in rsvps if r.status == 'going'),
        'maybe_count': sum(1 for r in rsvps if r.status == 'maybe'),
        'not_going_count': sum(1 for r in rsvps if r.status == 'not_going'),
        'my_rsvp': my_rsvp,
    }


@login_required
def create_group_event(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=data.get('group_id'))
    title = (data.get('title') or '').strip()[:160]
    event_time_raw = (data.get('event_time') or '').strip()
    if not title or not event_time_raw:
        return JsonResponse({'success': False, 'error': 'Event title and time are required.'}, status=400)
    dt = parse_datetime(event_time_raw)
    if dt is None:
        return JsonResponse({'success': False, 'error': 'Invalid date/time.'}, status=400)
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    ev = GroupEvent.objects.create(
        group=group,
        creator=request.user,
        title=title,
        description=(data.get('description') or '').strip()[:400],
        location=(data.get('location') or '').strip()[:200],
        event_time=dt,
    )
    _log_group_activity(group, request.user, f"{request.user.username} created event '{title}'")
    return JsonResponse({'success': True, 'event': _serialize_event(ev, request.user)})


@login_required
def list_group_events(request):
    group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=request.GET.get('group_id'))
    events = GroupEvent.objects.filter(group=group).select_related('creator').prefetch_related('rsvps')
    return JsonResponse({'success': True, 'events': [_serialize_event(e, request.user) for e in events]})


@login_required
def rsvp_group_event(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    ev = get_object_or_404(GroupEvent.objects.filter(group__members=request.user), id=data.get('event_id'))
    status = data.get('status')
    if status not in ('going', 'maybe', 'not_going'):
        return JsonResponse({'success': False, 'error': 'Invalid RSVP status.'}, status=400)
    GroupEventRSVP.objects.update_or_create(event=ev, user=request.user, defaults={'status': status})
    return JsonResponse({'success': True, 'event': _serialize_event(ev, request.user)})


# 60. GROUP MEMBER ACTIVITY LOG
@login_required
def get_group_activity(request):
    group = get_object_or_404(ChatGroup.objects.filter(members=request.user), id=request.GET.get('group_id'))
    logs = GroupActivityLog.objects.filter(group=group).select_related('actor')[:50]
    memberships = GroupMembership.objects.filter(group=group).select_related('user').order_by('-last_active_at')
    return JsonResponse({
        'success': True,
        'logs': [
            {
                'action': l.action,
                'created_at': timezone.localtime(l.created_at).strftime('%d %b %Y, %I:%M %p'),
            }
            for l in logs
        ],
        'members': [
            {
                'username': ms.user.username,
                'role': ms.role,
                'last_active_at': timezone.localtime(ms.last_active_at).strftime('%d %b %Y, %I:%M %p'),
            }
            for ms in memberships
        ],
    })
