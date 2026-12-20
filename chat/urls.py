from django.contrib.auth import views as auth_views
from django.urls import path
from accounts import views as account_views
from . import views

urlpatterns = [
    path('', views.home, name='home'),

    path('register/', account_views.register, name='register'),
    path('forgot/', account_views.forgot_account, name='forgot_account'),

    path(
        'login/',
        auth_views.LoginView.as_view(template_name='chat/login.html'),
        name='login'
    ),

    path('logout/', auth_views.LogoutView.as_view(), name='logout'),

    # User Profile & Profile Picture
    path('profile/', views.profile, name='profile'),
    path('update-status-message/', views.update_status_message, name='update_status_message'),

    # Media Uploads (1-to-1 and Group)
    path('upload-image/', views.upload_image, name='upload_image'),
    path('upload-file/', views.upload_file, name='upload_file'),
    path('upload-voice/', views.upload_voice, name='upload_voice'),

    # Forwarding, Bulk Actions & Search
    path('forward-message/', views.forward_message, name='forward_message'),
    path('bulk-forward/', views.bulk_forward, name='bulk_forward'),
    path('bulk-delete/', views.bulk_delete, name='bulk_delete'),
    path('search-messages/', views.search_messages, name='search_messages'),

    # Bookmarks, Edit History & Undo
    path('toggle-bookmark/', views.toggle_bookmark, name='toggle_bookmark'),
    path('list-bookmarks/', views.list_bookmarks, name='list_bookmarks'),
    path('edit-history/', views.get_edit_history, name='edit_history'),
    path('undo-action/', views.undo_action, name='undo_action'),

    # Scheduled Messages & Drafts
    path('schedule-message/', views.schedule_message, name='schedule_message'),
    path('list-scheduled/', views.list_scheduled_messages, name='list_scheduled'),
    path('cancel-scheduled/', views.cancel_scheduled_message, name='cancel_scheduled'),
    path('process-scheduled/', views.process_scheduled_messages, name='process_scheduled'),
    path('save-draft/', views.save_draft, name='save_draft'),

    # Chat Organization, Lock, Archive, Hide/Unhide
    path('update-chat-preference/', views.update_chat_preference, name='update_chat_preference'),
    path('unlock-chat/', views.unlock_chat, name='unlock_chat'),

    # Appearance (Theme, Background, Font Size)
    path('save-appearance/', views.save_appearance, name='save_appearance'),

    # Export, Import, Backup, Restore & Clear History
    path('export-chat/', views.export_chat, name='export_chat'),
    path('import-chat/', views.import_chat, name='import_chat'),
    path('create-backup/', views.create_backup, name='create_backup'),
    path('list-backups/', views.list_backups, name='list_backups'),
    path('restore-backup/', views.restore_backup, name='restore_backup'),
    path('download-backup/<int:backup_id>/', views.download_backup, name='download_backup'),
    path('delete-backup/', views.delete_backup, name='delete_backup'),
    path('clear-chat-history/', views.clear_chat_history, name='clear_chat_history'),

    # Block Users
    path('toggle-block/', views.toggle_block, name='toggle_block'),

    # End-to-End Encryption Public Key
    path('save-public-key/', views.save_public_key, name='save_public_key'),

    # Group Chat Management & Advanced Group Features (46-60)
    path('create-group/', views.create_group, name='create_group'),
    path('update-group-members/', views.update_group_members, name='update_group_members'),
    path('update-group-info/', views.update_group_info, name='update_group_info'),
    path('reset-group-invite/', views.reset_group_invite, name='reset_group_invite'),
    path('join/<str:invite_code>/', views.join_group_by_invite, name='join_group_by_invite'),
    path('list-join-requests/', views.list_join_requests, name='list_join_requests'),
    path('handle-join-request/', views.handle_join_request, name='handle_join_request'),
    path('set-member-role/', views.set_member_role, name='set_member_role'),
    path('toggle-pin-group-message/', views.toggle_pin_group_message, name='toggle_pin_group_message'),
    path('create-group-poll/', views.create_group_poll, name='create_group_poll'),
    path('list-group-polls/', views.list_group_polls, name='list_group_polls'),
    path('vote-group-poll/', views.vote_group_poll, name='vote_group_poll'),
    path('close-group-poll/', views.close_group_poll, name='close_group_poll'),
    path('create-group-event/', views.create_group_event, name='create_group_event'),
    path('list-group-events/', views.list_group_events, name='list_group_events'),
    path('rsvp-group-event/', views.rsvp_group_event, name='rsvp_group_event'),
    path('group-activity/', views.get_group_activity, name='group_activity'),
]
