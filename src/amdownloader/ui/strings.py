"""Every user-visible string in one place.

The plan requires grep-checkable literals: widgets and dialogs import :data:`TEXT` instead
of embedding text, so a wording change or a future translation touches exactly one file.
"""

from __future__ import annotations

TEXT: dict[str, str] = {    # window
    "app_title": "AM Downloader",
    # toolbar
    "toolbar_add": "Add",
    "toolbar_pause": "Pause",
    "toolbar_resume": "Resume",
    "toolbar_remove": "Remove",
    "toolbar_settings": "Settings",
    "toolbar_about": "About",
    "toolbar_quit": "Quit",
    "toolbar_update": "Update",
    # update window
    "update_title": "AM Downloader - Update",
    "update_current": "You have version {version}.",
    "update_checking": "Checking for updates...",
    "update_offline": "Could not reach GitHub. Check your connection and try again.",
    "update_available": "Version {version} is available.",
    "update_latest": "You are up to date ({version}).",
    "update_downloading": "Downloading the update...",
    "update_failed": "Update failed: {message}",
    "update_install": "Download and install",
    "update_check": "Check again",
    "update_confirm": "The app will close, install the update and start again. Continue?",
    # update install progress
    "update_progress": "Downloading the update... {done} of {total}",
    "update_progress_indeterminate": "Downloading the update...",
    "update_finished": "Downloaded. Restarting to install...",
    "update_cancel": "Cancel",
    "update_cancelling": "Cancelling...",
    "update_canceled": "Update canceled.",
    "update_manual": "Download manually",
    "update_details": "Show details",
    # failure headlines (raw exception only in the details box, never here)
    "update_failed_connect": "Could not reach the update server.",
    "update_failed_transfer": "The update download was interrupted.",
    "update_failed_size": "The downloaded update is incomplete or corrupted.",
    "update_failed_http": "The update server refused the download.",
    "update_failed_generic": "The update could not be installed.",
    "update_failed_hint": "A proxy may be needed (set it in Settings), or you can download "
                          "the update manually from the releases page.",
    "update_details_title": "Update error details",
    # automatic background update
    "update_auto_progress": "Downloading update {version}... {percent}% ({done} of {total})",
    "update_auto_failed": "The automatic update download failed: {message}",
    "update_ready_restart": "AM Downloader {version} is ready - restart to finish the update?",
    "update_restart_now": "Restart now",
    "update_restart_later": "Later",
    "update_ready_hint": "Update {version} is ready. Use Update in the toolbar to install it.",
    "update_deferred": "Update ready - installing as soon as the downloads finish.",
    "update_updated": "AM Downloader has been updated to {version}.",
    "update_rollback_failed": "The automatic update to {version} failed. The previous version "
                              "is running again. Details: {log}",
    # browser hand-off
    "settings_browser_api": "Accept downloads from the browser extension",
    "settings_api_port": "Browser API port:",
    "settings_api_token": "Pairing token:",
    "settings_copy": "Copy",
    "api_port_busy": "Browser API could not start: port {port} is in use.",
    # about window
    "about_title": "About AM Downloader",
    "about_version": "Version {version}",
    "about_designer": "Designed and developed by {author}",
    "about_country": "Made in {country}",
    "about_license": "Licence: MIT - free to use, modify and share.",
    "about_built_with": "Python 3.12 + tkinter. No runtime dependencies.",
    "about_close": "Close",
    # tree columns
    "column_name": "Name",
    "column_size": "Size",
    "column_progress": "Progress",
    "column_speed": "Speed",
    "column_conns": "Conns",
    "column_eta": "ETA",
    "column_state": "State",
    "column_host": "Host",
    # category sidebar
    "sidebar_title": "Categories",
    "category_all": "All",
    "category_active": "Active",
    "category_queued": "Queued",
    "category_paused": "Paused",
    "category_completed": "Completed",
    "category_failed": "Failed",
    "category_count": "{label} ({count})",
    # details pane
    "details_title": "Selected download",
    "details_file": "File:",
    "details_folder": "Folder:",
    "details_size": "Size:",
    "details_progress": "Transferred:",
    "details_speed": "Speed:",
    "details_eta": "Time left:",
    "details_conns": "Connections:",
    "details_state": "State:",
    "details_error": "Error:",
    "details_none": "Select a download to see its details.",
    "details_multi": "{count} selected, total size {size}, speed {speed}",
    # status bar
    "status_empty": "Ready",
    # add dialog
    "add_title": "Add download",
    "add_url": "URL:",
    "add_url_hint": "http:// or https://",
    "add_filename": "File name:",
    "add_filename_hint": "leave empty to use the server's name",
    "add_folder": "Folder:",
    "add_browse": "Browse...",
    "add_conns": "Connections:",
    "add_ok": "Add",
    "add_cancel": "Cancel",
    "add_error_scheme": "Enter an http:// or https:// URL.",
    "add_error_host": "The URL has no host.",
    "add_error_folder": "Choose a folder.",
    # settings dialog
    "settings_title": "Settings",
    "settings_folder": "Default folder:",
    "settings_conns": "Connections per download:",
    "settings_concurrent": "Simultaneous downloads:",
    "settings_auto_conns": "Choose automatically (up to the limit)",
    "settings_clipboard": "Watch the clipboard for URLs",
    "settings_startup": "Start with Windows",
    "settings_close_to_tray": "Closing the window keeps it running (minimise to taskbar)",
    "status_minimised": "Still running in the taskbar. Use Quit to exit.",
    "settings_startup_failed": "Windows refused to register the startup entry. "
                               "The setting has been turned back off.",
    "settings_theme": "Theme:",
    "settings_proxy": "Update proxy (blank = auto, \"direct\" = none):",
    "settings_auto_update": "Automatic updates:",
    "settings_auto_update_ask": "Ask before restarting to install",
    "settings_auto_update_auto": "Install automatically when no download is running",
    "settings_proxy_bad": "Enter a proxy like http://host:port, the word \"direct\", or leave "
                          "it blank for automatic.",
    "settings_theme_light": "Light",
    "settings_theme_dark": "Dark",
    "settings_theme_auto": "Auto (follow Windows)",
    "settings_theme_current": "Windows is currently set to {mode}",
    "settings_ok": "OK",
    "settings_cancel": "Cancel",
    "settings_bad_number": "Enter whole numbers for the limits.",
    # messages
    "error_title": "AM Downloader",
    "status_finished": "Finished: {name}",
    "status_failed": "Failed: {message}",
    "batch_rejected": "{action} failed: {message}",
    "remove_batch_confirm": "Remove {count} downloads from the list?\n\n"
                            "Files already on disk are left untouched; this only forgets "
                            "the download records and their resume state.",
    "open_folder_failed": "Could not open the folder:\n{path}",
    "add_rejected": "The download was not added:\n{message}",
    "settings_rejected": "The settings were not saved:\n{message}",
    # fallbacks
    "not_available": "--",
}

#: Human label for every lifecycle state the controller publishes.
STATE_LABELS: dict[str, str] = {
    "queued": "Queued",
    "active": "Downloading",
    "paused": "Paused",
    "complete": "Complete",
    "failed": "Failed",
    "canceled": "Canceled",
    "removed": "Removed",
}
