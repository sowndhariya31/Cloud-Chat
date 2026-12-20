import json

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.contrib.auth.models import User
from django.db.models import Q
from django.utils import timezone

from .models import (
    BlockedUser,
    ChatGroup,
    GroupMembership,
    GroupMessage,
    GroupMessageEditHistory,
    GroupMessageReaction,
    Message,
    MessageDeletion,
    MessageEditHistory,
    MessageReaction,
    UserStatus,
)


ALLOWED_REACTIONS = {"👍", "❤️", "😂", "😮", "😢", "🙏", "🔥"}


class ChatConsumer(AsyncWebsocketConsumer):

    presence_group_name = "online_users"

    async def connect(self):
        self.user = self.scope["user"]
        if not self.user.is_authenticated:
            await self.close()
            return

        self.receiver_id = self.scope["url_route"]["kwargs"]["user_id"]
        receiver = await self.get_receiver()
        if receiver is None or receiver.id == self.user.id:
            await self.close()
            return

        self.room_name = "_".join(
            sorted([str(self.user.id), str(self.receiver_id)])
        )
        self.room_group_name = f"chat_{self.room_name}"

        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self.channel_layer.group_add(self.presence_group_name, self.channel_name)
        await self.accept()

        last_seen_str = await self.touch_user_status()
        await self.channel_layer.group_send(
            self.presence_group_name,
            {
                "type": "user_status",
                "user_id": self.user.id,
                "username": self.user.username,
                "status": "online",
                "last_seen": last_seen_str,
            }
        )

    async def disconnect(self, close_code):
        if hasattr(self, "room_group_name"):
            await self.channel_layer.group_discard(self.room_group_name, self.channel_name)
        if hasattr(self, "presence_group_name"):
            await self.channel_layer.group_discard(self.presence_group_name, self.channel_name)
            last_seen_str = await self.touch_user_status()
            await self.channel_layer.group_send(
                self.presence_group_name,
                {
                    "type": "user_status",
                    "user_id": self.user.id,
                    "username": self.user.username,
                    "status": "offline",
                    "last_seen": last_seen_str,
                }
            )

    async def receive(self, text_data):
        try:
            data = json.loads(text_data)
        except (json.JSONDecodeError, TypeError):
            return

        event_type = data.get("type")

        # Typing indicator
        if event_type == "typing":
            if await self.is_blocked_with_receiver():
                return
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    "type": "typing_status",
                    "username": self.user.username,
                    "is_typing": bool(data.get("is_typing", False))
                }
            )
            return

        # Toggle emoji reaction
        if event_type == "toggle_reaction":
            message_id = data.get("message_id")
            emoji = (data.get("emoji") or "").strip()
            if not message_id or emoji not in ALLOWED_REACTIONS:
                return
            reactions = await self.toggle_reaction(message_id, emoji)
            if reactions is not None:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        "type": "reaction_updated",
                        "message_id": int(message_id),
                        "reactions": reactions,
                    }
                )
            return

        # Edit message
        if event_type == "edit_message":
            message_id = data.get("message_id")
            edited_text = (data.get("message") or "").strip()
            if not message_id or not edited_text:
                return
            is_encrypted = bool(data.get("is_encrypted", False))
            updated_message = await self.edit_message(
                message_id, edited_text, is_encrypted
            )
            if updated_message:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        "type": "message_edited",
                        "message_id": updated_message["id"],
                        "message": updated_message["message"],
                        "is_encrypted": updated_message["is_encrypted"],
                        "username": self.user.username
                    }
                )
            return

        # Message delivered
        if event_type == "delivered":
            message_id = data.get("message_id")
            if message_id:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        "type": "message_status",
                        "message_id": message_id,
                        "status": "delivered",
                        "username": self.user.username
                    }
                )
            return

        # Message read
        if event_type == "read":
            message_id = data.get("message_id")
            if message_id:
                updated = await self.mark_single_message_as_read(message_id)
                if updated:
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            "type": "message_status",
                            "message_id": message_id,
                            "status": "read",
                            "username": self.user.username
                        }
                    )
            return

        # Delete message for me
        if event_type == "delete_for_me":
            message_id = data.get("message_id")
            if message_id:
                deleted = await self.delete_message_for_me(message_id)
                if deleted:
                    await self.send(
                        text_data=json.dumps({
                            "type": "message_deleted_for_me",
                            "message_id": message_id
                        })
                    )
            return

        # Delete message for everyone
        if event_type == "delete_for_everyone":
            message_id = data.get("message_id")
            if message_id:
                deleted = await self.delete_message_for_everyone(message_id)
                if deleted:
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            "type": "message_deleted",
                            "message_id": message_id
                        }
                    )
            return

        # Receive new chat message with optional reply and optional E2EE
        message_text = (data.get("message") or "").strip()
        if not message_text:
            return

        receiver = await self.get_receiver()
        if receiver is None:
            return

        if await self.is_blocked_with_receiver():
            await self.send(text_data=json.dumps({
                "type": "error",
                "error": "Messaging is blocked between you and this user."
            }))
            return

        reply_to_id = data.get("reply_to_id")
        is_encrypted = bool(data.get("is_encrypted", False))

        message_data = await self.save_message(
            message_text, receiver, reply_to_id, is_encrypted
        )
        if message_data is None:
            return

        await self.channel_layer.group_send(
            self.room_group_name,
            {
                "type": "chat_message",
                "message": message_text,
                "username": self.user.username,
                "message_id": message_data["id"],
                "reply_to_id": message_data["reply_to_id"],
                "reply_to_text": message_data["reply_to_text"],
                "reply_to_username": message_data["reply_to_username"],
                "reply_to_image_url": message_data["reply_to_image_url"],
                "is_encrypted": message_data["is_encrypted"],
            }
        )

    async def chat_message(self, event):
        await self.send(
            text_data=json.dumps({
                "type": "message",
                "message": event.get("message", ""),
                "username": event["username"],
                "message_id": event["message_id"],
                "image_url": event.get("image_url"),
                "file_url": event.get("file_url"),
                "file_name": event.get("file_name", ""),
                "voice_url": event.get("voice_url"),
                "forwarded_from": event.get("forwarded_from", ""),
                "reply_to_id": event.get("reply_to_id"),
                "reply_to_text": event.get("reply_to_text"),
                "reply_to_username": event.get("reply_to_username"),
                "reply_to_image_url": event.get("reply_to_image_url", ""),
                "is_encrypted": event.get("is_encrypted", False),
            })
        )

    async def reaction_updated(self, event):
        await self.send(
            text_data=json.dumps({
                "type": "reaction_updated",
                "message_id": event["message_id"],
                "reactions": event["reactions"],
            })
        )

    async def block_status(self, event):
        await self.send(
            text_data=json.dumps({
                "type": "block_status",
                "blocker_username": event["blocker_username"],
                "blocked_username": event["blocked_username"],
                "is_blocked": event["is_blocked"],
            })
        )

    async def message_edited(self, event):
        await self.send(
            text_data=json.dumps({
                "type": "message_edited",
                "message_id": event["message_id"],
                "message": event["message"],
                "is_encrypted": event.get("is_encrypted", False),
                "username": event["username"]
            })
        )

    async def message_status(self, event):
        await self.send(
            text_data=json.dumps({
                "type": "message_status",
                "message_id": event["message_id"],
                "status": event["status"],
                "username": event["username"]
            })
        )

    async def user_status(self, event):
        await self.send(
            text_data=json.dumps({
                "type": "status",
                "user_id": event.get("user_id"),
                "username": event["username"],
                "status": event["status"],
                "last_seen": event.get("last_seen", ""),
            })
        )

    async def profile_updated(self, event):
        await self.send(
            text_data=json.dumps({
                "type": "profile_updated",
                "user_id": event["user_id"],
                "username": event["username"],
                "old_username": event.get("old_username", event["username"]),
                "avatar_url": event.get("avatar_url", ""),
                "bio": event.get("bio", ""),
                "status_message": event.get("status_message", ""),
                "changed_fields": event.get("changed_fields", []),
            })
        )

    @database_sync_to_async
    def touch_user_status(self):
        st, created = UserStatus.objects.get_or_create(user=self.user)
        if not created:
            st.save()
        return timezone.localtime(st.last_seen).strftime("%d %b, %I:%M %p")

    async def typing_status(self, event):
        await self.send(
            text_data=json.dumps({
                "type": "typing",
                "username": event["username"],
                "is_typing": event["is_typing"]
            })
        )

    async def message_deleted(self, event):
        await self.send(
            text_data=json.dumps({
                "type": "message_deleted",
                "message_id": event["message_id"]
            })
        )

    @database_sync_to_async
    def get_receiver(self):
        try:
            return User.objects.get(id=self.receiver_id)
        except User.DoesNotExist:
            return None

    @database_sync_to_async
    def is_blocked_with_receiver(self):
        return BlockedUser.objects.filter(
            Q(blocker=self.user, blocked_id=self.receiver_id) |
            Q(blocker_id=self.receiver_id, blocked=self.user)
        ).exists()

    @database_sync_to_async
    def toggle_reaction(self, message_id, emoji):
        try:
            message_id = int(message_id)
        except (ValueError, TypeError):
            return None

        message = Message.objects.filter(
            id=message_id,
            is_deleted_for_everyone=False,
        ).filter(
            Q(sender=self.user, receiver_id=self.receiver_id) |
            Q(sender_id=self.receiver_id, receiver=self.user)
        ).first()
        if message is None:
            return None

        existing = MessageReaction.objects.filter(
            message=message, user=self.user, emoji=emoji
        ).first()
        if existing:
            existing.delete()
        else:
            MessageReaction.objects.create(
                message=message, user=self.user, emoji=emoji
            )

        grouped = {}
        for r in MessageReaction.objects.filter(message=message).select_related("user"):
            entry = grouped.setdefault(r.emoji, {"emoji": r.emoji, "count": 0, "users": []})
            entry["count"] += 1
            entry["users"].append(r.user.username)
        return list(grouped.values())

    @database_sync_to_async
    def edit_message(self, message_id, edited_text, is_encrypted=False):
        try:
            message_id = int(message_id)
        except (ValueError, TypeError):
            return None

        message = Message.objects.filter(
            id=message_id,
            sender=self.user,
            receiver_id=self.receiver_id,
            is_deleted_for_everyone=False,
        ).filter(
            Q(image="") | Q(image__isnull=True),
            Q(file="") | Q(file__isnull=True),
            Q(voice_message="") | Q(voice_message__isnull=True),
        ).first()
        if message is None:
            return None

        if message.message != edited_text:
            MessageEditHistory.objects.create(
                message=message,
                previous_text=message.message,
                is_encrypted=message.is_encrypted,
            )

        message.message = edited_text
        message.is_edited = True
        message.is_encrypted = is_encrypted
        message.save(update_fields=["message", "is_edited", "is_encrypted"])
        return {
            "id": message.id,
            "message": message.message,
            "is_encrypted": message.is_encrypted,
        }

    @database_sync_to_async
    def save_message(self, message_text, receiver, reply_to_id=None, is_encrypted=False):
        reply_message = None
        if reply_to_id not in (None, ""):
            try:
                reply_to_id = int(reply_to_id)
            except (ValueError, TypeError):
                return None

            reply_message = Message.objects.filter(id=reply_to_id).filter(
                Q(sender=self.user, receiver=receiver) |
                Q(sender=receiver, receiver=self.user)
            ).first()
            if reply_message is None:
                return None

        message = Message.objects.create(
            sender=self.user,
            receiver=receiver,
            message=message_text,
            reply_to=reply_message,
            is_encrypted=is_encrypted,
        )

        reply_text = None
        reply_username = None
        reply_image_url = ""
        if reply_message:
            reply_username = reply_message.sender.username
            if reply_message.is_deleted_for_everyone:
                reply_text = "This message was deleted"
            elif reply_message.is_encrypted:
                reply_text = "🔒 Encrypted message"
            elif reply_message.message:
                reply_text = reply_message.message[:100]
            elif reply_message.image:
                reply_text = "📷 Image"
                reply_image_url = reply_message.image.url
            elif reply_message.voice_message:
                reply_text = "🎤 Voice message"
            elif reply_message.file:
                reply_text = f"📄 {reply_message.file_name or 'Document'}"

        return {
            "id": message.id,
            "reply_to_id": reply_message.id if reply_message else None,
            "reply_to_text": reply_text,
            "reply_to_username": reply_username,
            "reply_to_image_url": reply_image_url,
            "is_encrypted": message.is_encrypted,
        }

    @database_sync_to_async
    def mark_single_message_as_read(self, message_id):
        updated = Message.objects.filter(
            id=message_id,
            sender_id=self.receiver_id,
            receiver=self.user,
            is_read=False
        ).update(is_read=True)
        return updated > 0

    @database_sync_to_async
    def delete_message_for_me(self, message_id):
        message = Message.objects.filter(id=message_id).filter(
            Q(sender=self.user, receiver_id=self.receiver_id) |
            Q(sender_id=self.receiver_id, receiver=self.user)
        ).first()
        if not message:
            return False
        MessageDeletion.objects.get_or_create(message=message, user=self.user)
        return True

    @database_sync_to_async
    def delete_message_for_everyone(self, message_id):
        message = Message.objects.filter(
            id=message_id,
            sender=self.user,
            receiver_id=self.receiver_id,
            is_deleted_for_everyone=False
        ).first()
        if not message:
            return False

        if message.image:
            message.image.delete(save=False)
        if message.file:
            message.file.delete(save=False)
        if message.voice_message:
            message.voice_message.delete(save=False)

        message.message = ""
        message.file_name = ""
        message.is_encrypted = False
        message.is_deleted_for_everyone = True
        message.save(update_fields=[
            "message", "image", "file", "file_name",
            "voice_message", "is_encrypted", "is_deleted_for_everyone"
        ])
        return True


class GroupChatConsumer(AsyncWebsocketConsumer):

    presence_group_name = "online_users"

    async def connect(self):
        self.user = self.scope["user"]
        if not self.user.is_authenticated:
            await self.close()
            return

        self.group_id = self.scope["url_route"]["kwargs"]["group_id"]
        is_member = await self.check_membership()
        if not is_member:
            await self.close()
            return

        self.room_group_name = f"group_{self.group_id}"
        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self.channel_layer.group_add(self.presence_group_name, self.channel_name)
        await self.accept()

        last_seen_str = await self.touch_user_status()
        await self.channel_layer.group_send(
            self.presence_group_name,
            {
                "type": "user_status",
                "user_id": self.user.id,
                "username": self.user.username,
                "status": "online",
                "last_seen": last_seen_str,
            }
        )

    async def disconnect(self, close_code):
        if hasattr(self, "room_group_name"):
            await self.channel_layer.group_discard(self.room_group_name, self.channel_name)
        if hasattr(self, "presence_group_name"):
            await self.channel_layer.group_discard(self.presence_group_name, self.channel_name)
            last_seen_str = await self.touch_user_status()
            await self.channel_layer.group_send(
                self.presence_group_name,
                {
                    "type": "user_status",
                    "user_id": self.user.id,
                    "username": self.user.username,
                    "status": "offline",
                    "last_seen": last_seen_str,
                }
            )

    async def receive(self, text_data):
        try:
            data = json.loads(text_data)
        except (json.JSONDecodeError, TypeError):
            return

        event_type = data.get("type")

        if event_type == "typing":
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    "type": "typing_status",
                    "username": self.user.username,
                    "is_typing": bool(data.get("is_typing", False)),
                }
            )
            return

        if event_type == "edit_message":
            message_id = data.get("message_id")
            edited_text = (data.get("message") or "").strip()
            if not message_id or not edited_text:
                return
            updated = await self.edit_group_message(message_id, edited_text)
            if updated:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        "type": "message_edited",
                        "message_id": updated["id"],
                        "message": updated["message"],
                        "username": self.user.username,
                    }
                )
            return

        if event_type == "delete_for_everyone":
            message_id = data.get("message_id")
            if message_id:
                deleted = await self.delete_group_message(message_id)
                if deleted:
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            "type": "message_deleted",
                            "message_id": message_id,
                        }
                    )
            return

        # Group message reaction
        if event_type == "toggle_reaction":
            message_id = data.get("message_id")
            emoji = (data.get("emoji") or "").strip()
            if not message_id or emoji not in ALLOWED_REACTIONS:
                return
            reactions = await self.toggle_group_reaction(message_id, emoji)
            if reactions is not None:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        "type": "reaction_updated",
                        "message_id": int(message_id),
                        "reactions": reactions,
                    }
                )
            return

        message_text = (data.get("message") or "").strip()
        if not message_text:
            return
        reply_to_id = data.get("reply_to_id")
        is_announcement = bool(data.get("is_announcement", False))
        saved = await self.save_group_message(message_text, reply_to_id, is_announcement)
        if not saved:
            return
        if saved.get("error"):
            await self.send(text_data=json.dumps({
                "type": "error",
                "error": saved["error"],
            }))
            return

        await self.channel_layer.group_send(
            self.room_group_name,
            {
                "type": "group_chat_message",
                "message": message_text,
                "username": self.user.username,
                "message_id": saved["id"],
                "is_announcement": saved["is_announcement"],
                "reply_to_id": saved["reply_to_id"],
                "reply_to_text": saved["reply_to_text"],
                "reply_to_username": saved["reply_to_username"],
                "reply_to_image_url": saved["reply_to_image_url"],
            }
        )

    async def group_chat_message(self, event):
        await self.send(text_data=json.dumps({
            "type": "message",
            "message": event.get("message", ""),
            "username": event["username"],
            "message_id": event["message_id"],
            "image_url": event.get("image_url"),
            "file_url": event.get("file_url"),
            "file_name": event.get("file_name", ""),
            "voice_url": event.get("voice_url"),
            "forwarded_from": event.get("forwarded_from", ""),
            "is_announcement": event.get("is_announcement", False),
            "reply_to_id": event.get("reply_to_id"),
            "reply_to_text": event.get("reply_to_text"),
            "reply_to_username": event.get("reply_to_username"),
            "reply_to_image_url": event.get("reply_to_image_url", ""),
        }))

    async def reaction_updated(self, event):
        await self.send(text_data=json.dumps({
            "type": "reaction_updated",
            "message_id": event["message_id"],
            "reactions": event["reactions"],
        }))

    async def group_message_pinned(self, event):
        await self.send(text_data=json.dumps({
            "type": "group_message_pinned",
            "message_id": event["message_id"],
            "is_pinned": event["is_pinned"],
            "pinned_by": event.get("pinned_by", ""),
            "snippet": event.get("snippet", ""),
        }))

    async def message_edited(self, event):
        await self.send(text_data=json.dumps({
            "type": "message_edited",
            "message_id": event["message_id"],
            "message": event["message"],
            "username": event["username"],
        }))

    async def message_deleted(self, event):
        await self.send(text_data=json.dumps({
            "type": "message_deleted",
            "message_id": event["message_id"],
        }))

    async def typing_status(self, event):
        await self.send(text_data=json.dumps({
            "type": "typing",
            "username": event["username"],
            "is_typing": event["is_typing"],
        }))

    async def user_status(self, event):
        await self.send(text_data=json.dumps({
            "type": "status",
            "user_id": event.get("user_id"),
            "username": event["username"],
            "status": event["status"],
            "last_seen": event.get("last_seen", ""),
        }))

    async def profile_updated(self, event):
        await self.send(text_data=json.dumps({
            "type": "profile_updated",
            "user_id": event["user_id"],
            "username": event["username"],
            "old_username": event.get("old_username", event["username"]),
            "avatar_url": event.get("avatar_url", ""),
            "bio": event.get("bio", ""),
            "status_message": event.get("status_message", ""),
            "changed_fields": event.get("changed_fields", []),
        }))

    @database_sync_to_async
    def touch_user_status(self):
        st, created = UserStatus.objects.get_or_create(user=self.user)
        if not created:
            st.save()
        return timezone.localtime(st.last_seen).strftime("%d %b, %I:%M %p")

    @database_sync_to_async
    def check_membership(self):
        return ChatGroup.objects.filter(id=self.group_id, members=self.user).exists()

    @database_sync_to_async
    def toggle_group_reaction(self, message_id, emoji):
        try:
            message_id = int(message_id)
        except (ValueError, TypeError):
            return None
        gm = GroupMessage.objects.filter(
            id=message_id, group_id=self.group_id, is_deleted_for_everyone=False
        ).first()
        if gm is None:
            return None
        existing = GroupMessageReaction.objects.filter(
            message=gm, user=self.user, emoji=emoji
        ).first()
        if existing:
            existing.delete()
        else:
            GroupMessageReaction.objects.create(message=gm, user=self.user, emoji=emoji)
        grouped = {}
        for r in GroupMessageReaction.objects.filter(message=gm).select_related("user"):
            entry = grouped.setdefault(r.emoji, {"emoji": r.emoji, "count": 0, "users": []})
            entry["count"] += 1
            entry["users"].append(r.user.username)
        return list(grouped.values())

    @database_sync_to_async
    def save_group_message(self, text, reply_to_id=None, is_announcement=False):
        group = ChatGroup.objects.filter(id=self.group_id).first()
        if not group:
            return None
        ms, _ = GroupMembership.objects.get_or_create(
            group=group,
            user=self.user,
            defaults={"role": "owner" if group.creator_id == self.user.id else "member"}
        )
        ms.save(update_fields=["last_active_at"])
        role = "owner" if group.creator_id == self.user.id else ms.role
        if group.only_admins_can_post and role not in ("owner", "admin", "moderator"):
            return {"error": "Only admins and moderators can post in this group."}
        if is_announcement and role not in ("owner", "admin", "moderator"):
            is_announcement = False

        reply_msg = None
        if reply_to_id not in (None, ""):
            try:
                reply_id_int = int(reply_to_id)
            except (ValueError, TypeError):
                return None
            reply_msg = GroupMessage.objects.filter(
                group_id=self.group_id, id=reply_id_int
            ).select_related("sender").first()
            if reply_msg is None:
                return None

        msg = GroupMessage.objects.create(
            group_id=self.group_id,
            sender=self.user,
            message=text,
            reply_to=reply_msg,
            is_announcement=is_announcement,
        )
        rep_text = None
        rep_user = None
        rep_img = ""
        if reply_msg:
            rep_user = reply_msg.sender.username
            if reply_msg.is_deleted_for_everyone:
                rep_text = "This message was deleted"
            elif reply_msg.message:
                rep_text = reply_msg.message[:100]
            elif reply_msg.image:
                rep_text = "📷 Image"
                rep_img = reply_msg.image.url
            elif reply_msg.voice_message:
                rep_text = "🎤 Voice message"
            elif reply_msg.file:
                rep_text = f"📄 {reply_msg.file_name or 'Document'}"

        return {
            "id": msg.id,
            "is_announcement": msg.is_announcement,
            "reply_to_id": reply_msg.id if reply_msg else None,
            "reply_to_text": rep_text,
            "reply_to_username": rep_user,
            "reply_to_image_url": rep_img,
        }

    @database_sync_to_async
    def edit_group_message(self, message_id, text):
        try:
            message_id = int(message_id)
        except (ValueError, TypeError):
            return None
        msg = GroupMessage.objects.filter(
            id=message_id,
            group_id=self.group_id,
            sender=self.user,
            is_deleted_for_everyone=False,
        ).filter(
            Q(image="") | Q(image__isnull=True),
            Q(file="") | Q(file__isnull=True),
            Q(voice_message="") | Q(voice_message__isnull=True),
        ).first()
        if not msg:
            return None
        if msg.message != text:
            GroupMessageEditHistory.objects.create(
                message=msg,
                previous_text=msg.message,
            )
        msg.message = text
        msg.is_edited = True
        msg.save(update_fields=["message", "is_edited"])
        return {"id": msg.id, "message": msg.message}

    @database_sync_to_async
    def delete_group_message(self, message_id):
        msg = GroupMessage.objects.filter(
            id=message_id,
            group_id=self.group_id,
            sender=self.user,
            is_deleted_for_everyone=False,
        ).first()
        if not msg:
            return False
        if msg.image:
            msg.image.delete(save=False)
        if msg.file:
            msg.file.delete(save=False)
        if msg.voice_message:
            msg.voice_message.delete(save=False)
        msg.message = ""
        msg.file_name = ""
        msg.is_deleted_for_everyone = True
        msg.save(update_fields=[
            "message", "image", "file", "file_name",
            "voice_message", "is_deleted_for_everyone"
        ])
        return True
