from django.db import models
from django.contrib.auth.models import User


# Message Model (1-to-1 Chat)
class Message(models.Model):

    sender = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='sent_messages'
    )

    receiver = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='received_messages'
    )

    message = models.TextField(blank=True)

    # Image Sharing
    image = models.ImageField(
        upload_to='chat_images/',
        blank=True,
        null=True
    )

    # File / Document Sharing
    file = models.FileField(
        upload_to='chat_files/',
        blank=True,
        null=True
    )

    file_name = models.CharField(
        max_length=255,
        blank=True,
        default=''
    )

    # Voice Message
    voice_message = models.FileField(
        upload_to='chat_voices/',
        blank=True,
        null=True
    )

    # Reply Message
    reply_to = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='replies'
    )

    # Forwarded Message Attribution
    forwarded_from = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='forwarded_messages'
    )

    timestamp = models.DateTimeField(auto_now_add=True)

    # Read Receipt
    is_read = models.BooleanField(default=False)

    # Delete for Everyone
    is_deleted_for_everyone = models.BooleanField(default=False)

    # Edit Message
    is_edited = models.BooleanField(default=False)

    # End-to-End Encryption Flag
    is_encrypted = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.sender} to {self.receiver}: {self.message[:30]}"


# Message Reactions
class MessageReaction(models.Model):

    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name='reactions'
    )

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='message_reactions'
    )

    emoji = models.CharField(max_length=16)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['message', 'user', 'emoji'],
                name='unique_reaction_per_user_message_emoji'
            )
        ]

    def __str__(self):
        return f"{self.user.username} reacted {self.emoji} on {self.message_id}"


# Delete for Me
class MessageDeletion(models.Model):

    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name='deletions'
    )

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='deleted_messages'
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['message', 'user'],
                name='unique_message_deletion_per_user'
            )
        ]

    def __str__(self):
        return f"{self.user.username} deleted message {self.message.id}"


# User Online / Offline Status Model
class UserStatus(models.Model):

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='status'
    )

    last_seen = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user.username} - {self.last_seen}"


# User Profile, Avatar & E2EE Public Key
class UserProfile(models.Model):

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='profile'
    )

    avatar = models.ImageField(
        upload_to='avatars/',
        blank=True,
        null=True
    )

    bio = models.CharField(
        max_length=250,
        blank=True,
        default=''
    )

    status_message = models.CharField(
        max_length=120,
        blank=True,
        default=''
    )

    profile_notifications = models.BooleanField(default=True)

    # Browser-generated ECDH P-256 public key (JWK JSON string)
    public_key = models.TextField(
        blank=True,
        default=''
    )

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Profile: {self.user.username}"


# Blocked Users
class BlockedUser(models.Model):

    blocker = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='blocking'
    )

    blocked = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='blocked_by'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['blocker', 'blocked'],
                name='unique_block_pair'
            )
        ]

    def __str__(self):
        return f"{self.blocker.username} blocked {self.blocked.username}"


# Group Chat
class ChatGroup(models.Model):

    name = models.CharField(max_length=120)

    description = models.CharField(
        max_length=255,
        blank=True,
        default=''
    )

    avatar = models.ImageField(
        upload_to='group_avatars/',
        blank=True,
        null=True
    )

    invite_code = models.CharField(
        max_length=64,
        blank=True,
        default='',
        db_index=True
    )

    require_approval = models.BooleanField(default=False)
    only_admins_can_post = models.BooleanField(default=False)
    only_admins_can_edit_info = models.BooleanField(default=True)

    creator = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='created_groups'
    )

    members = models.ManyToManyField(
        User,
        related_name='chat_groups'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


# Group Member Roles & Activity
class GroupMembership(models.Model):

    ROLE_CHOICES = [
        ('owner', 'Owner'),
        ('admin', 'Admin'),
        ('moderator', 'Moderator'),
        ('member', 'Member'),
    ]

    group = models.ForeignKey(
        ChatGroup,
        on_delete=models.CASCADE,
        related_name='memberships'
    )

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='group_memberships'
    )

    role = models.CharField(
        max_length=16,
        choices=ROLE_CHOICES,
        default='member'
    )

    joined_at = models.DateTimeField(auto_now_add=True)
    last_active_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['group', 'user'],
                name='unique_group_membership'
            )
        ]

    def __str__(self):
        return f"{self.user.username} ({self.role}) in {self.group.name}"


# Group Chat Messages
class GroupMessage(models.Model):

    group = models.ForeignKey(
        ChatGroup,
        on_delete=models.CASCADE,
        related_name='messages'
    )

    sender = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='group_messages'
    )

    message = models.TextField(blank=True)

    image = models.ImageField(
        upload_to='group_images/',
        blank=True,
        null=True
    )

    file = models.FileField(
        upload_to='group_files/',
        blank=True,
        null=True
    )

    file_name = models.CharField(
        max_length=255,
        blank=True,
        default=''
    )

    voice_message = models.FileField(
        upload_to='group_voices/',
        blank=True,
        null=True
    )

    reply_to = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='replies'
    )

    forwarded_from = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='forwarded_group_messages'
    )

    timestamp = models.DateTimeField(auto_now_add=True)

    is_edited = models.BooleanField(default=False)
    is_deleted_for_everyone = models.BooleanField(default=False)
    is_announcement = models.BooleanField(default=False)
    is_pinned = models.BooleanField(default=False)
    pinned_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pinned_group_messages'
    )

    def __str__(self):
        return f"[{self.group.name}] {self.sender.username}: {self.message[:30]}"


# Group Message Reactions
class GroupMessageReaction(models.Model):

    message = models.ForeignKey(
        GroupMessage,
        on_delete=models.CASCADE,
        related_name='reactions'
    )

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='group_message_reactions'
    )

    emoji = models.CharField(max_length=16)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['message', 'user', 'emoji'],
                name='unique_group_reaction'
            )
        ]

    def __str__(self):
        return f"{self.user.username} reacted {self.emoji} on gmsg {self.message_id}"


# Group Join Requests
class GroupJoinRequest(models.Model):

    group = models.ForeignKey(
        ChatGroup,
        on_delete=models.CASCADE,
        related_name='join_requests'
    )

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='group_join_requests'
    )

    status = models.CharField(max_length=16, default='pending')  # pending|approved|rejected
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['group', 'user'],
                name='unique_group_join_request'
            )
        ]

    def __str__(self):
        return f"JoinReq({self.user.username} -> {self.group.name}: {self.status})"


# Group Polls
class GroupPoll(models.Model):

    group = models.ForeignKey(
        ChatGroup,
        on_delete=models.CASCADE,
        related_name='polls'
    )

    creator = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='created_polls'
    )

    question = models.CharField(max_length=255)
    is_closed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"Poll({self.group.name}: {self.question[:40]})"


class GroupPollOption(models.Model):

    poll = models.ForeignKey(
        GroupPoll,
        on_delete=models.CASCADE,
        related_name='options'
    )

    text = models.CharField(max_length=160)

    def __str__(self):
        return self.text


class GroupPollVote(models.Model):

    poll = models.ForeignKey(
        GroupPoll,
        on_delete=models.CASCADE,
        related_name='votes'
    )

    option = models.ForeignKey(
        GroupPollOption,
        on_delete=models.CASCADE,
        related_name='votes'
    )

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='poll_votes'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['poll', 'user'],
                name='unique_vote_per_poll_user'
            )
        ]


# Group Events
class GroupEvent(models.Model):

    group = models.ForeignKey(
        ChatGroup,
        on_delete=models.CASCADE,
        related_name='events'
    )

    creator = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='created_group_events'
    )

    title = models.CharField(max_length=160)
    description = models.CharField(max_length=400, blank=True, default='')
    event_time = models.DateTimeField()
    location = models.CharField(max_length=200, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['event_time', 'id']

    def __str__(self):
        return f"Event({self.group.name}: {self.title})"


class GroupEventRSVP(models.Model):

    event = models.ForeignKey(
        GroupEvent,
        on_delete=models.CASCADE,
        related_name='rsvps'
    )

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='group_event_rsvps'
    )

    status = models.CharField(max_length=16, default='going')  # going|maybe|not_going
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['event', 'user'],
                name='unique_rsvp_per_event_user'
            )
        ]


# Group Member Activity Log
class GroupActivityLog(models.Model):

    group = models.ForeignKey(
        ChatGroup,
        on_delete=models.CASCADE,
        related_name='activity_logs'
    )

    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='group_activities'
    )

    action = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"[{self.group.name}] {self.action}"


# Message Edit History (1-to-1)
class MessageEditHistory(models.Model):

    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name='edit_history'
    )

    previous_text = models.TextField()

    is_encrypted = models.BooleanField(default=False)

    edited_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-edited_at', '-id']

    def __str__(self):
        return f"History for message {self.message_id} at {self.edited_at}"


# Group Message Edit History
class GroupMessageEditHistory(models.Model):

    message = models.ForeignKey(
        GroupMessage,
        on_delete=models.CASCADE,
        related_name='edit_history'
    )

    previous_text = models.TextField()

    edited_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-edited_at', '-id']

    def __str__(self):
        return f"History for group message {self.message_id} at {self.edited_at}"


# Message Bookmarks (1-to-1 or Group)
class MessageBookmark(models.Model):

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='bookmarked_messages'
    )

    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='bookmarks'
    )

    group_message = models.ForeignKey(
        GroupMessage,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='bookmarks'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        target = f"msg {self.message_id}" if self.message_id else f"gmsg {self.group_message_id}"
        return f"{self.user.username} bookmarked {target}"


# Scheduled Messages (1-to-1 or Group)
class ScheduledMessage(models.Model):

    sender = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='scheduled_messages'
    )

    receiver = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='incoming_scheduled_messages'
    )

    group = models.ForeignKey(
        ChatGroup,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='scheduled_messages'
    )

    message = models.TextField()

    send_at = models.DateTimeField()

    is_sent = models.BooleanField(default=False)

    is_cancelled = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['send_at', 'id']

    def __str__(self):
        return f"Scheduled by {self.sender.username} at {self.send_at}"


# Draft Messages (per user per chat/group)
class MessageDraft(models.Model):

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='drafts'
    )

    receiver = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='drafts_for_user'
    )

    group = models.ForeignKey(
        ChatGroup,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='drafts'
    )

    content = models.TextField(blank=True, default='')

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Draft by {self.user.username}: {self.content[:30]}"


# Per-user Chat Preferences (Category, Label, Favorite, Lock, Hide, Archive)
class ChatPreference(models.Model):

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='chat_preferences'
    )

    peer = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='peer_preferences'
    )

    group = models.ForeignKey(
        ChatGroup,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='group_preferences'
    )

    category = models.CharField(max_length=50, blank=True, default='General')
    custom_label = models.CharField(max_length=40, blank=True, default='')
    label_color = models.CharField(max_length=20, blank=True, default='#2563eb')

    is_favorite = models.BooleanField(default=False)
    is_locked = models.BooleanField(default=False)
    lock_pin_hash = models.CharField(max_length=255, blank=True, default='')
    is_hidden = models.BooleanField(default=False)
    is_archived = models.BooleanField(default=False)

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        target = f"user:{self.peer_id}" if self.peer_id else f"group:{self.group_id}"
        return f"Pref({self.user.username} -> {target})"


# User Appearance Customization (Theme, Background, Font Size)
class UserAppearance(models.Model):

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='appearance'
    )

    theme = models.CharField(max_length=20, default='light')
    chat_bg = models.CharField(max_length=255, default='#f8fafc')
    font_size = models.CharField(max_length=10, default='medium')

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Appearance({self.user.username}: {self.theme}, {self.font_size})"


# Server-Side Chat Backups (for Backup & Restore)
class ChatBackup(models.Model):

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='chat_backups'
    )

    name = models.CharField(max_length=120)
    payload_json = models.TextField()
    message_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"Backup({self.user.username}: {self.name}, {self.message_count} msgs)"
