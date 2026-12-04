import os
import sys
import threading
import customtkinter as ctk
from pathlib import Path
from tkinter import filedialog, messagebox
from PIL import Image

from Auth import get_credentials, get_credentials_path, remove_provider_token
from DriveClient import (
    get_drive_service,
    list_folder,
    search_drive,
    download_file,
    download_folder_recursive,
    estimate_selection_size,
    format_bytes,
    FOLDER_MIME,
)
from assets.DropboxClient import (
    DropboxClient,
    download_folder_recursive as download_dropbox_folder_recursive,
    estimate_selection_size as estimate_dropbox_selection_size,
    get_dropbox_app_key,
)
from SharedLinkClient import (
    download_shared_items,
    get_shared_link_provider,
    list_shared_link,
)

ctk.set_appearance_mode("System")
ctk.set_default_color_theme("blue")


# ---------------------------------------------------------------------------
# Color system
# Each value is a (light, dark) tuple, matching customtkinter's convention.
# ---------------------------------------------------------------------------
COLOR = {
    "bg": ("#E8EBF4", "#222831"),
    "surface": ("#FFFFFF", "#393E46"),
    "surface_alt": ("#DADEED", "#5D6573"),
    "surface_dark": ("#B7C2DB", "#181C22"),
    "border": ("#E2D9C9", "#595D63"),
    "text": ("#20232B", "#FFFFFF"),
    "text_muted": ("#18191C", "#858A9C"),
    "accent": ("#6E8FA8", "#7FA3BC"),
    "accent_hover": ("#5C7A90", "#6C90A8"),
    "success": ("#238847", "#238847"),
    "success_hover": ("#176B35", "#176B35"),
    "danger": ("#C0393B", "#C0393B"),
    "danger_hover": ("#962B2D", "#962B2D"),
}

FONT_FAMILY = "Helvetica"
SIDEBAR_WIDTH = 320
SIDEBAR_PADX = 16


def font(size, weight="normal"):
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)


# ---------------------------------------------------------------------------
# A single row in the file/folder list
# ---------------------------------------------------------------------------
class DriveItemRow(ctk.CTkFrame):
    def __init__(self, master, item, folder_mime, open_folder_callback, on_change=None):
        super().__init__(
            master,
            corner_radius=10,
            fg_color=COLOR["surface"],
            border_width=1,
            border_color=COLOR["border"],
        )
        self.item = item
        self.is_folder = item["mimeType"] == folder_mime
        

        self.grid_columnconfigure(1, weight=1)

        icon = "\U0001F4C1" if self.is_folder else "\U0001F4C4"
        self.icon_label = ctk.CTkLabel(self, text=icon, font=font(16), width=28)
        self.icon_label.grid(row=0, column=0, padx=(14, 4), pady=10, sticky="w")

        self.checkbox = ctk.CTkCheckBox(
            self,
            text=item["name"],
            font=font(13),
            text_color=COLOR["text"],
            fg_color=COLOR["accent"],
            hover_color=COLOR["accent_hover"],
            checkbox_width=18,
            checkbox_height=18,
            command=on_change,
        )
        self.checkbox.grid(row=0, column=1, padx=(0, 12), pady=10, sticky="w")

        if self.is_folder:
            self.open_button = ctk.CTkButton(
                self,
                text="Open  \u2192",
                width=74,
                height=28,
                corner_radius=8,
                font=font(12),
                fg_color=COLOR["surface_alt"],
                text_color=COLOR["text"],
                hover_color=COLOR["border"],
                command=lambda folder=item: open_folder_callback(folder),
            )
            self.open_button.grid(row=0, column=2, padx=(0, 12), pady=8)

        self._bind_hover(self)

    def _bind_hover(self, widget):
        widget.bind("<Enter>", lambda e: self.configure(fg_color=COLOR["surface_alt"]))
        widget.bind("<Leave>", lambda e: self.configure(fg_color=COLOR["surface"]))
        for child in widget.winfo_children():
            if child is not getattr(self, "open_button", None):
                self._bind_hover(child)

    def get(self):
        return self.checkbox.get() == 1

    def select(self):
        self.checkbox.select()

    def deselect(self):
        self.checkbox.deselect()


# ---------------------------------------------------------------------------
# Scrollable list container
# ---------------------------------------------------------------------------
class DriveItemPicker(ctk.CTkScrollableFrame):
    def __init__(self, master, open_folder_callback, on_selection_changed=None, **kwargs):
        super().__init__(master, fg_color="transparent", **kwargs)
        self.grid_columnconfigure(0, weight=1)
        self.rows = []
        self.open_folder_callback = open_folder_callback
        self.on_selection_changed = on_selection_changed

    def _notify(self):
        if self.on_selection_changed:
            self.on_selection_changed()

    def load_items(self, items, folder_mime):
        for row in self.rows:
            row.destroy()
        self.rows.clear()

        if not items:
            empty = ctk.CTkLabel(
                self,
                text="This folder is empty.",
                font=font(13),
                text_color=COLOR["text_muted"],
            )
            empty.grid(row=0, column=0, pady=30)
            self.rows.append(empty)
            self._notify()
            return

        for i, item in enumerate(items):
            row = DriveItemRow(self, item, folder_mime, self.open_folder_callback, on_change=self._notify)
            row.grid(row=i, column=0, padx=2, pady=4, sticky="ew")
            self.rows.append(row)

        self._notify()

    def get_selected_items(self):
        return [row.item for row in self.rows if isinstance(row, DriveItemRow) and row.get()]

    def select_all(self):
        for row in self.rows:
            if isinstance(row, DriveItemRow):
                row.select()
        self._notify()

    def clear_all(self):
        for row in self.rows:
            if isinstance(row, DriveItemRow):
                row.deselect()
        self._notify()


# ---------------------------------------------------------------------------
# Sidebar section header
# ---------------------------------------------------------------------------
def section_label(master, text):
    return ctk.CTkLabel(
        master,
        text=text.upper(),
        font=font(11, "bold"),
        text_color=COLOR["text_muted"],
        anchor="w",
    )


# ---------------------------------------------------------------------------
# Main application window
# ---------------------------------------------------------------------------
class DriveApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title("Direct To Drive")
        self.geometry("1160x720")
        self.minsize(760, 520)
        self.configure(fg_color=COLOR["bg"])

        self.signed_in = False
        self.google_auth_in_progress = False
        self.creds = None
        self.service = None
        self.active_screen = "Google Drive"

        self.dropbox_client = None
        self.dropbox_signed_in = False
        self.dropbox_auth_in_progress = False
        self.dropbox_account_name = ""
        self.link_download_running = False
        self.shared_link_loaded = False
        self.shared_link_url = ""
        self.shared_link_load_after_id = None
        self._last_shared_link_entry_value = ""
        self.shared_link_provider = None
        self.shared_link_files = []
        self.shared_link_current_path = ""
        self.shared_link_current_folder_name = "Shared Link"
        self.shared_link_folder_history = []
        self.dropbox_current_path = ""
        self.dropbox_current_folder_name = "Dropbox"
        self.dropbox_folder_history = []
        self.dropbox_current_items = []
        self.dropbox_search_mode = False
        self.dropbox_search_after_id = None

        self.current_folder_id = "root"
        self.current_folder_name = "My Drive"
        self.folder_history = []  # list of (id, name)
        self.current_items = []
        self.conflict_mode = "rename"
        self.cancel_requested = False

        self.search_mode = False
        self.search_after_id = None
        self.last_search_query = ""

        self._selection_calc_gen = 0
        self._layout_after_id = None

        self.grid_columnconfigure(0, weight=0, minsize=SIDEBAR_WIDTH)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()
        self._build_main_panel()

        #Starting Location is Desktop
        desktop_path = Path.home() / "Desktop"
        if desktop_path.exists():
            self.path_entry.insert(0, str(desktop_path))
        self.bind("<Configure>", self._schedule_responsive_layout)
        self.after(0, self._update_responsive_layout)
        self.on_tab_changed()

    # ------------------------------------------------------------------
    # Sidebar
    # ------------------------------------------------------------------
    def _build_sidebar(self):
        sidebar = ctk.CTkScrollableFrame(
            self,
            width=SIDEBAR_WIDTH,
            corner_radius=0,
            fg_color=COLOR["surface"],
        )
        self.sidebar = sidebar
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_columnconfigure(0, weight=1)
        sidebar.grid_rowconfigure(10, weight=1)
        self.source_icons = self._load_source_icons()

        # Brand
        brand = ctk.CTkFrame(sidebar, fg_color="transparent")
        brand.grid(row=0, column=0, padx=SIDEBAR_PADX, pady=(26, 4), sticky="ew")
        ctk.CTkLabel(
            brand, text="Drive \u2192 SSD", font=font(20, "bold"), text_color=COLOR["text"]
        ).pack(anchor="w")
        ctk.CTkLabel(
            brand,
            text="Google Drive & Dropbox backup tool",
            font=font(12),
            text_color=COLOR["text_muted"],
        ).pack(anchor="w")

        section_label(sidebar, "Sources").grid(
            row=1, column=0, padx=SIDEBAR_PADX, pady=(16, 5), sticky="ew"
        )
        navigation = ctk.CTkFrame(sidebar, fg_color="transparent")
        navigation.grid(row=2, column=0, padx=SIDEBAR_PADX, pady=(0, 10), sticky="ew")
        navigation.grid_columnconfigure(0, weight=1)
        self.source_selector = ctk.CTkButton(
            navigation,
            text="Google Drive  \u25be",
            image=self.source_icons["Google Drive"],
            compound="left",
            font=font(13, "bold"),
            height=38,
            corner_radius=9,
            anchor="w",
            fg_color=COLOR["surface_alt"],
            text_color=COLOR["text"],
            hover_color=COLOR["border"],
            command=self.toggle_source_menu,
        )
        self.source_selector.grid(row=0, column=0, sticky="ew")
        self.source_menu = ctk.CTkFrame(
            navigation,
            corner_radius=9,
            fg_color=COLOR["surface"],
            border_width=1,
            border_color=COLOR["border"],
        )
        self.source_menu.grid(row=1, column=0, pady=(4, 0), sticky="ew")
        self.source_menu.grid_columnconfigure(0, weight=1)
        self.source_menu.grid_remove()
        for row, screen in enumerate(("Google Drive", "Dropbox Drive", "Shared Link")):
            button = ctk.CTkButton(
                self.source_menu,
                text=screen,
                image=self.source_icons[screen],
                compound="left",
                font=font(13, "bold"),
                height=34,
                corner_radius=9,
                anchor="w",
                fg_color="transparent",
                text_color=COLOR["text"],
                hover_color=COLOR["surface_alt"],
                command=lambda selected=screen: self.select_source_screen(selected),
            )
            button.grid(row=row, column=0, padx=4, pady=2, sticky="ew")

        # Account status card
        account_card = ctk.CTkFrame(sidebar, corner_radius=12, fg_color=COLOR["surface_alt"])
        account_card.grid(row=3, column=0, padx=SIDEBAR_PADX, pady=(4, 6), sticky="ew")
        account_card.grid_columnconfigure(1, weight=1)

        self.status_dot = ctk.CTkLabel(
            account_card, text="\u25CF", font=font(14), text_color=COLOR["danger"], width=16
        )
        self.status_dot.grid(row=0, column=0, padx=(14, 4), pady=12)

        self.status_label = ctk.CTkLabel(
            account_card,
            text="Not signed in",
            font=font(12),
            text_color=COLOR["text"],
            anchor="w",
        )
        self.status_label.grid(row=0, column=1, padx=(0, 14), pady=12, sticky="ew")

        self.provider_action_frame = ctk.CTkFrame(sidebar, fg_color="transparent")
        self.provider_action_frame.grid(
            row=4, column=0, padx=SIDEBAR_PADX, pady=(4, 12), sticky="ew"
        )
        self.provider_action_frame.grid_columnconfigure(0, weight=1)
        self.login_button = ctk.CTkButton(
            self.provider_action_frame,
            text="Sign in with Google",
            font=font(13, "bold"),
            height=38,
            corner_radius=10,
            fg_color=COLOR["accent"],
            hover_color=COLOR["accent_hover"],
            command=self.handle_login,
        )
        self.login_button.grid(row=0, column=0, sticky="ew")
        self.sign_out_button = ctk.CTkButton(
            self.provider_action_frame,
            text="Sign out",
            font=font(12),
            height=34,
            corner_radius=9,
            fg_color=COLOR["surface_alt"],
            text_color=COLOR["text"],
            hover_color=COLOR["border"],
            command=self.sign_out_active_provider,
        )
        self.sign_out_button.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.sign_out_button.grid_remove()
        self.dropbox_link_entry = ctk.CTkEntry(
            self.provider_action_frame,
            placeholder_text="Paste a Google Drive or Dropbox link",
            font=font(12),
            height=38,
            corner_radius=10,
            border_color=COLOR["border"],
        )
        self.dropbox_link_entry.grid(row=0, column=0, sticky="ew")
        self.dropbox_link_entry.grid_remove()
        self.dropbox_link_entry.bind("<KeyRelease>", self.on_link_entry_change)
        self.dropbox_link_entry.bind("<Return>", self.load_shared_link)
        self.dropbox_link_entry.bind(
            "<<Paste>>", self.on_link_entry_paste, add="+"
        )
        self.dropbox_link_entry.bind(
            "<<PasteSelection>>", self.on_link_entry_paste, add="+"
        )

        # Destination section
        section_label(sidebar, "Destination").grid(row=5, column=0, padx=SIDEBAR_PADX, pady=(4, 6), sticky="ew")

        self.path_entry = ctk.CTkEntry(
            sidebar,
            placeholder_text="Choose external SSD folder",
            font=font(12),
            height=34,
            corner_radius=8,
            border_color=COLOR["border"],
        )
        self.path_entry.grid(row=6, column=0, padx=SIDEBAR_PADX, pady=(0, 6), sticky="ew")


        destination_actions = ctk.CTkFrame(sidebar, fg_color="transparent")
        destination_actions.grid(row=7, column=0, padx=SIDEBAR_PADX, pady=(0, 10), sticky="ew")
        destination_actions.grid_columnconfigure((0, 1), weight=1)

        self.browse_button = ctk.CTkButton(
            destination_actions,
            text="Browse…",
            font=font(12),
            height=32,
            corner_radius=8,
            fg_color=COLOR["surface_alt"],
            text_color=COLOR["text"],
            hover_color=COLOR["border"],
            command=self.browse_folder,
        )
        self.browse_button.grid(row=0, column=0, padx=(0, 4), sticky="ew")

        self.open_destination_button = ctk.CTkButton(
            destination_actions,
            text="Open Folder",
            font=font(12),
            height=32,
            corner_radius=8,
            fg_color=COLOR["surface_alt"],
            text_color=COLOR["text"],
            hover_color=COLOR["border"],
            command=self.open_destination_folder,
        )
        self.open_destination_button.grid(row=0, column=1, padx=(4, 0), sticky="ew")

        # Actions section
        section_label(sidebar, "Actions").grid(row=8, column=0, padx=SIDEBAR_PADX, pady=(4, 6), sticky="ew")

        actions = ctk.CTkFrame(sidebar, fg_color="transparent")
        actions.grid(row=9, column=0, padx=SIDEBAR_PADX, pady=(0, 8), sticky="ew")
        actions.grid_columnconfigure((0, 1), weight=1)

        def small_button(parent, text, command):
            return ctk.CTkButton(
                parent,
                text=text,
                font=font(12),
                height=32,
                corner_radius=8,
                fg_color=COLOR["surface_alt"],
                text_color=COLOR["text"],
                hover_color=COLOR["border"],
                state="disabled",
                command=command,
            )

        self.refresh_button = small_button(actions, "\u21BB Refresh", self.refresh_active)
        self.refresh_button.grid(row=0, column=0, columnspan=2, padx=0, pady=(0, 6), sticky="ew")

        self.select_all_button = small_button(actions, "Select All", self.select_all_active)
        self.select_all_button.grid(row=1, column=0, padx=(0, 4), sticky="ew")

        self.clear_button = small_button(actions, "Deselect", self.clear_active)
        self.clear_button.grid(row=1, column=1, padx=(4, 0), sticky="ew")

        # Selection summary — sits right above the download button
        summary_card = ctk.CTkFrame(sidebar, corner_radius=12, fg_color=COLOR["bg"])
        summary_card.grid(row=11, column=0, padx=SIDEBAR_PADX, pady=(0, 8), sticky="ew")
        summary_card.grid_columnconfigure(0, weight=1)

        self.selection_count_label = ctk.CTkLabel(
            summary_card,
            text="No items selected",
            font=font(13, "bold"),
            text_color=COLOR["text"],
            anchor="w",
        )
        self.selection_count_label.grid(row=0, column=0, padx=14, pady=(10, 0), sticky="ew")

        self.selection_size_label = ctk.CTkLabel(
            summary_card,
            text="",
            font=font(12),
            text_color=COLOR["text_muted"],
            anchor="w",
        )
        self.selection_size_label.grid(row=1, column=0, padx=14, pady=(0, 10), sticky="ew")

        # Download button pinned toward the bottom
        self.download_button = ctk.CTkButton(
            sidebar,
            text="\u2B07  Download Selected",
            font=font(13, "bold"),
            height=42,
            corner_radius=10,
            fg_color=COLOR["success"],
            hover_color=COLOR["success_hover"],
            text_color="#FFFFFF",
            text_color_disabled=("#F2F4F7", "#C3C8D0"),
            state="disabled",
            command=self.download_selected,
        )
        self.download_button.grid(row=12, column=0, padx=SIDEBAR_PADX, pady=(8, 12), sticky="sew")

        self.cancel_button = ctk.CTkButton(
            sidebar,
            text="Cancel Download",
            font=font(12, "bold"),
            height=36,
            corner_radius=10,
            fg_color=COLOR["danger"],
            hover_color=COLOR["danger_hover"],
            text_color="#FFFFFF",
            text_color_disabled=("#F2F4F7", "#C3C8D0"),
            state="disabled",
            command=self.cancel_download,
        )
        self.cancel_button.grid(row=13, column=0, padx=SIDEBAR_PADX, pady=(0, 16), sticky="ew")

    def _load_source_icons(self):
        assets = Path(__file__).resolve().parent / "assets"
        icon_files = {
            "Google Drive": "Google_Icon_small.png",
            "Dropbox Drive": "DropBox_Icon_small.png",
            "Shared Link": "Link_Icon_small.png",
        }
        icons = {}
        for screen, filename in icon_files.items():
            with Image.open(assets / filename) as image:
                icons[screen] = ctk.CTkImage(
                    light_image=image.copy(),
                    dark_image=image.copy(),
                    size=(24, 24),
                )
        return icons

    def toggle_source_menu(self):
        if self.source_menu.winfo_ismapped():
            self.source_menu.grid_remove()
        else:
            self.source_menu.grid(row=1, column=0, pady=(4, 0), sticky="ew")

    def select_source_screen(self, screen):
        self.source_menu.grid_remove()
        self.on_tab_changed(screen)

    def _schedule_responsive_layout(self, event=None):
        if event is not None and event.widget is not self:
            return
        if self._layout_after_id:
            self.after_cancel(self._layout_after_id)
        self._layout_after_id = self.after(100, self._update_responsive_layout)

    def _update_responsive_layout(self):
        self._layout_after_id = None
        window_width = max(self.winfo_width(), 760)
        sidebar_width = min(320, max(240, int(window_width * 0.28)))
        self.grid_columnconfigure(0, minsize=sidebar_width)
        self.sidebar.configure(width=sidebar_width)
        horizontal_padding = 16 if window_width < 1000 else 24
        self.main_panel.grid_configure(padx=horizontal_padding, pady=16)
        content_width = max(200, window_width - sidebar_width - 3 * horizontal_padding)
        self.dropbox_help_label.configure(wraplength=content_width)
        self.shared_link_help_label.configure(wraplength=max(200, content_width - 24))
        self.dropbox_link_status.configure(wraplength=max(200, content_width - 24))
        for label in (
            self.breadcrumb_label,
            self.dropbox_breadcrumb_label,
            self.shared_link_breadcrumb_label,
            self.progress_label,
        ):
            label.configure(wraplength=max(180, content_width - 120))
        self.status_label.configure(wraplength=max(160, sidebar_width - 76))
        self.selection_count_label.configure(
            wraplength=max(170, sidebar_width - 60)
        )
        self.selection_size_label.configure(
            wraplength=max(170, sidebar_width - 60)
        )

    # ------------------------------------------------------------------
    # Main panel
    # ------------------------------------------------------------------
    def _build_main_panel(self):
        main = ctk.CTkFrame(self, fg_color="transparent")
        self.main_panel = main
        main.grid(row=0, column=1, padx=24, pady=24, sticky="nsew")
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(0, weight=1)

        self.screen_container = ctk.CTkFrame(main, fg_color="transparent")
        self.screen_container.grid(row=0, column=0, sticky="nsew")
        self.screen_container.grid_columnconfigure(0, weight=1)
        self.screen_container.grid_rowconfigure(0, weight=1)
        self.screens = {
            "Google Drive": ctk.CTkFrame(self.screen_container, fg_color="transparent"),
            "Dropbox Drive": ctk.CTkFrame(self.screen_container, fg_color="transparent"),
            "Shared Link": ctk.CTkFrame(self.screen_container, fg_color="transparent"),
        }
        for screen in self.screens.values():
            screen.grid(row=0, column=0, sticky="nsew")
        self._build_dropbox_tab(self.screens["Dropbox Drive"])
        self._build_dropbox_link_tab(self.screens["Shared Link"])

        main = self.screens["Google Drive"]
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(2, weight=1)

        # Breadcrumb / toolbar
        toolbar = ctk.CTkFrame(main, fg_color="transparent")
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        toolbar.grid_columnconfigure(1, weight=1)

        self.back_button = ctk.CTkButton(
            toolbar,
            text="\u2190",
            width=36,
            height=34,
            corner_radius=8,
            font=font(14),
            fg_color=COLOR["surface"],
            text_color=COLOR["text"],
            hover_color=COLOR["surface_alt"],
            border_width=1,
            border_color=COLOR["border"],
            state="disabled",
            command=self.go_back,
        )
        self.back_button.grid(row=0, column=0, padx=(0, 10))

        self.breadcrumb_label = ctk.CTkLabel(
            toolbar,
            text="My Drive",
            font=font(18, "bold"),
            text_color=COLOR["text"],
            anchor="w",
        )
        self.breadcrumb_label.grid(row=0, column=1, sticky="w")

        self.item_count_label = ctk.CTkLabel(
            toolbar, text="", font=font(12), text_color=COLOR["text_muted"]
        )
        self.item_count_label.grid(row=0, column=2, sticky="e", padx=(10, 0))

        #Search Item bar
        search_row = ctk.CTkFrame(main, fg_color="transparent")
        search_row.grid(row=1, column=0, sticky="ew", pady=(4, 8))
        search_row.grid_columnconfigure(0, weight=1)

        self.search_entry = ctk.CTkEntry(
            search_row,
            placeholder_text="Search files and folders in this view",
            font=font(12),
            height=34,
            corner_radius=8,
            border_color=COLOR["border"],
        )
        self.search_entry.grid(row=0, column=0, sticky="ew")
        self.search_entry.bind("<KeyRelease>", self.on_search_change)



        # File list
        self.item_picker = DriveItemPicker(
            main,
            open_folder_callback=self.open_folder,
            on_selection_changed=self.on_selection_changed,
        )
        self.item_picker.grid(row=2, column=0, sticky="nsew")

        self._render_placeholder("Sign in with Google to browse your Drive.")

        # Status bar
        status_bar = ctk.CTkFrame(main, corner_radius=10, fg_color=COLOR["surface"])
        status_bar.grid(row=3, column=0, sticky="ew", pady=(14, 0))
        status_bar.grid_columnconfigure(0, weight=1)

        self.progress_bar = ctk.CTkProgressBar(
            status_bar,
            height=6,
            corner_radius=3,
            progress_color=COLOR["accent"],
            fg_color=COLOR["surface_alt"],
        )
        self.progress_bar.grid(row=0, column=0, padx=16, pady=(14, 6), sticky="ew")
        self.progress_bar.set(0)

        self.progress_label = ctk.CTkLabel(
            status_bar,
            text="Not signed in",
            font=font(12),
            text_color=COLOR["text_muted"],
            anchor="w",
        )
        self.progress_label.grid(row=1, column=0, padx=16, pady=(0, 14), sticky="ew")

    def _build_dropbox_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(3, weight=1)

        self.dropbox_help_label = ctk.CTkLabel(
            tab,
            text=(
                "Sign in with your Dropbox user account using the sidebar button. "
                "Set dropbox_app_key in credentials.json. In the Dropbox app console, "
                "enable files.metadata.read, files.content.read, and sharing.read; register "
                "http://localhost:53682/callback as a redirect URI."
            ),
            font=font(11),
            text_color=COLOR["text_muted"],
            anchor="w",
            wraplength=700,
        )
        self.dropbox_help_label.grid(row=0, column=0, sticky="ew", pady=(8, 10))

        toolbar = ctk.CTkFrame(tab, fg_color="transparent")
        toolbar.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        toolbar.grid_columnconfigure(1, weight=1)
        self.dropbox_back_button = ctk.CTkButton(
            toolbar,
            text="\u2190",
            width=36,
            height=34,
            corner_radius=8,
            font=font(14),
            fg_color=COLOR["surface"],
            text_color=COLOR["text"],
            hover_color=COLOR["surface_alt"],
            border_width=1,
            border_color=COLOR["border"],
            state="disabled",
            command=self.go_back_dropbox,
        )
        self.dropbox_back_button.grid(row=0, column=0, padx=(0, 10))
        self.dropbox_breadcrumb_label = ctk.CTkLabel(
            toolbar,
            text="Dropbox",
            font=font(18, "bold"),
            text_color=COLOR["text"],
            anchor="w",
        )
        self.dropbox_breadcrumb_label.grid(row=0, column=1, sticky="w")
        self.dropbox_item_count_label = ctk.CTkLabel(
            toolbar, text="", font=font(12), text_color=COLOR["text_muted"]
        )
        self.dropbox_item_count_label.grid(row=0, column=2, sticky="e", padx=(10, 0))

        self.dropbox_search_entry = ctk.CTkEntry(
            tab,
            placeholder_text="Search files and folders in Dropbox",
            font=font(12),
            height=34,
            corner_radius=8,
            border_color=COLOR["border"],
        )
        self.dropbox_search_entry.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        self.dropbox_search_entry.bind("<KeyRelease>", self.on_dropbox_search_change)
        self.dropbox_item_picker = DriveItemPicker(
            tab,
            open_folder_callback=self.open_dropbox_folder,
            on_selection_changed=self.on_selection_changed,
        )
        self.dropbox_item_picker.grid(row=3, column=0, sticky="nsew")
        self._render_dropbox_placeholder("Sign in with Dropbox to browse your files.")

    def _build_dropbox_link_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(3, weight=1)
        ctk.CTkLabel(
            tab,
            text="Browse a Google Drive or Dropbox shared link",
            font=font(20, "bold"),
            text_color=COLOR["text"],
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", padx=12, pady=(24, 8))
        self.shared_link_help_label = ctk.CTkLabel(
            tab,
            text=(
                "Paste a shareable link in the sidebar to load its contents automatically. "
                "Use Refresh to reload it, then choose files or folders to download. "
                "Dropbox shared folders require signing in to Dropbox first."
            ),
            font=font(12),
            text_color=COLOR["text_muted"],
            anchor="w",
            wraplength=700,
        )
        self.shared_link_help_label.grid(
            row=1, column=0, sticky="ew", padx=12, pady=(0, 18)
        )

        toolbar = ctk.CTkFrame(tab, fg_color="transparent")
        toolbar.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 8))
        toolbar.grid_columnconfigure(1, weight=1)
        self.shared_link_back_button = ctk.CTkButton(
            toolbar,
            text="\u2190",
            width=36,
            height=34,
            corner_radius=8,
            font=font(14),
            fg_color=COLOR["surface"],
            text_color=COLOR["text"],
            hover_color=COLOR["surface_alt"],
            border_width=1,
            border_color=COLOR["border"],
            state="disabled",
            command=self.go_back_shared_link,
        )
        self.shared_link_back_button.grid(row=0, column=0, padx=(0, 10))
        self.shared_link_breadcrumb_label = ctk.CTkLabel(
            toolbar,
            text="Shared Link",
            font=font(18, "bold"),
            text_color=COLOR["text"],
            anchor="w",
        )
        self.shared_link_breadcrumb_label.grid(row=0, column=1, sticky="w")
        self.shared_link_item_count_label = ctk.CTkLabel(
            toolbar, text="", font=font(12), text_color=COLOR["text_muted"]
        )
        self.shared_link_item_count_label.grid(row=0, column=2, sticky="e", padx=(10, 0))

        self.shared_link_item_picker = DriveItemPicker(
            tab,
            open_folder_callback=self.open_shared_link_folder,
            on_selection_changed=self.on_selection_changed,
        )
        self.shared_link_item_picker.grid(row=3, column=0, sticky="nsew", padx=12)
        self.dropbox_link_status = ctk.CTkLabel(
            tab,
            text="",
            font=font(12),
            text_color=COLOR["text_muted"],
            anchor="w",
            wraplength=700,
        )
        self.dropbox_link_status.grid(row=4, column=0, sticky="ew", padx=12, pady=(8, 10))

    def _render_dropbox_placeholder(self, message):
        for row in self.dropbox_item_picker.rows:
            row.destroy()
        self.dropbox_item_picker.rows.clear()
        label = ctk.CTkLabel(
            self.dropbox_item_picker,
            text=message,
            font=font(13),
            text_color=COLOR["text_muted"],
        )
        label.grid(row=0, column=0, pady=40)
        self.dropbox_item_picker.rows.append(label)

    def _render_placeholder(self, message):
        for row in self.item_picker.rows:
            row.destroy()
        self.item_picker.rows.clear()
        label = ctk.CTkLabel(
            self.item_picker,
            text=message,
            font=font(13),
            text_color=COLOR["text_muted"],
        )
        label.grid(row=0, column=0, pady=40)
        self.item_picker.rows.append(label)

    def on_tab_changed(self, screen=None):
        if screen in self.screens:
            self.active_screen = screen
        selected_screen = self.active_screen
        for name, screen_frame in self.screens.items():
            if name == selected_screen:
                screen_frame.grid(row=0, column=0, sticky="nsew")
            else:
                screen_frame.grid_remove()

        self.source_selector.configure(
            text=f"{selected_screen}  \u25be",
            image=self.source_icons[selected_screen],
        )
        if selected_screen == "Shared Link":
            self.login_button.grid_remove()
            self.sign_out_button.grid_remove()
            self.dropbox_link_entry.grid(row=0, column=0, sticky="ew")
        else:
            self.dropbox_link_entry.grid_remove()
            self.login_button.grid(row=0, column=0, sticky="ew")
            self.sign_out_button.grid(row=1, column=0, sticky="ew", pady=(6, 0))

        if selected_screen == "Google Drive":
            ready = self.signed_in
            self.status_dot.configure(
                text_color=COLOR["success"] if ready else COLOR["danger"]
            )
            self.status_label.configure(
                text="Google Drive connected" if ready else "Google Drive not signed in"
            )
            self.login_button.configure(
                text="Switch Google account" if ready else "Sign in with Google",
                command=(
                    lambda: self.handle_login(force_reauth=True)
                    if ready
                    else self.handle_login()
                ),
                state="disabled" if self.google_auth_in_progress else "normal",
            )
            self.sign_out_button.configure(
                state=(
                    "normal"
                    if ready and not self.google_auth_in_progress
                    else "disabled"
                )
            )
        elif selected_screen == "Dropbox Drive":
            ready = self.dropbox_signed_in
            self.status_dot.configure(
                text_color=COLOR["success"] if ready else COLOR["danger"]
            )
            self.status_label.configure(
                text="Dropbox account connected" if ready else "Dropbox not signed in"
            )
            self.login_button.configure(
                text="Switch Dropbox account" if ready else "Sign in with Dropbox",
                command=(
                    self.handle_dropbox_reauthorize
                    if ready
                    else self.handle_dropbox_login
                ),
                state="disabled" if self.dropbox_auth_in_progress else "normal",
            )
            self.sign_out_button.configure(
                state=(
                    "normal"
                    if ready and not self.dropbox_auth_in_progress
                    else "disabled"
                )
            )
        else:
            ready = (
                self.shared_link_loaded
                and bool(self.shared_link_item_picker.get_selected_items())
                and not self.link_download_running
            )
            self.status_dot.configure(text_color=COLOR["success"])
            self.status_label.configure(
                text="Shared link loaded" if self.shared_link_loaded else "Paste a share link"
            )

        self.on_selection_changed()

        for button in (self.refresh_button, self.select_all_button, self.clear_button):
            button.configure(
                state="normal"
                if (
                    self.shared_link_loaded and not self.link_download_running
                    if selected_screen == "Shared Link"
                    else ready
                )
                else "disabled"
            )
        if selected_screen == "Shared Link":
            self.download_button.configure(
                text="Download Selected" if self.shared_link_loaded else "Load Link",
                command=(
                    self.download_selected
                    if self.shared_link_loaded
                    else self.load_shared_link
                ),
                state=(
                    "normal"
                    if ready
                    or (
                        not self.shared_link_loaded
                        and bool(self.dropbox_link_entry.get().strip())
                        and not self.link_download_running
                    )
                    else "disabled"
                ),
            )
        else:
            self.download_button.configure(
                text="\u2B07  Download Selected",
                command=self.download_selected,
                state="normal" if ready else "disabled",
            )
        self.back_button.configure(
            state="normal"
            if selected_screen == "Google Drive" and self.folder_history
            else "disabled"
        )
        self.dropbox_back_button.configure(
            state="normal"
            if selected_screen == "Dropbox Drive" and self.dropbox_folder_history
            else "disabled"
        )
        self.shared_link_back_button.configure(
            state="normal"
            if selected_screen == "Shared Link" and self.shared_link_folder_history
            else "disabled"
        )

    def on_link_entry_change(self, event=None):
        if self.active_screen == "Shared Link":
            link = self.dropbox_link_entry.get().strip()
            if link != self.shared_link_url:
                self.shared_link_loaded = False
                self.shared_link_provider = None
                self.shared_link_files = []
                self.shared_link_folder_history.clear()
                self.shared_link_current_path = ""
                self.shared_link_item_picker.load_items([], FOLDER_MIME)
                self.shared_link_breadcrumb_label.configure(text="Shared Link")
                self.shared_link_item_count_label.configure(text="")
                self.dropbox_link_status.configure(text="")
            self.on_tab_changed()
            if link != self._last_shared_link_entry_value:
                self._last_shared_link_entry_value = link
                self._schedule_shared_link_load(link)

    def on_link_entry_paste(self, event=None):
        self.after_idle(self._load_pasted_shared_link)

    def _load_pasted_shared_link(self):
        if self.active_screen != "Shared Link":
            return
        self.on_link_entry_change()
        self._schedule_shared_link_load(self.dropbox_link_entry.get().strip())

    def _schedule_shared_link_load(self, link):
        if self.shared_link_load_after_id:
            self.after_cancel(self.shared_link_load_after_id)
            self.shared_link_load_after_id = None
        if not link:
            return
        try:
            get_shared_link_provider(link)
        except ValueError:
            return
        self.shared_link_load_after_id = self.after(
            700, lambda expected_link=link: self._load_shared_link_if_current(expected_link)
        )

    def _load_shared_link_if_current(self, expected_link):
        self.shared_link_load_after_id = None
        if (
            self.active_screen == "Shared Link"
            and self.dropbox_link_entry.get().strip() == expected_link
            and not self.link_download_running
        ):
            self.load_shared_link()

    def refresh_active(self):
        if self.active_screen == "Google Drive":
            self.load_files()
        elif self.active_screen == "Dropbox Drive":
            self.load_dropbox_files()
        elif self.active_screen == "Shared Link" and self.shared_link_loaded:
            self.load_shared_link()

    def select_all_active(self):
        if self.active_screen == "Google Drive":
            self.item_picker.select_all()
        elif self.active_screen == "Dropbox Drive":
            self.dropbox_item_picker.select_all()
        elif self.active_screen == "Shared Link":
            self.shared_link_item_picker.select_all()

    def clear_active(self):
        if self.active_screen == "Google Drive":
            self.item_picker.clear_all()
        elif self.active_screen == "Dropbox Drive":
            self.dropbox_item_picker.clear_all()
        elif self.active_screen == "Shared Link":
            self.shared_link_item_picker.clear_all()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def browse_folder(self):
        folder = filedialog.askdirectory()
        if folder:
            self.path_entry.delete(0, "end")
            self.path_entry.insert(0, folder)

    def open_destination_folder(self):
        folder = self.path_entry.get().strip()
        if not folder:
            messagebox.showwarning("No destination", "Choose a destination folder first.")
            return

        if not os.path.isdir(folder):
            messagebox.showerror("Folder not found", "That destination folder does not exist.")
            return

        try:
            if os.name == "nt":
                os.startfile(folder)
            elif sys.platform == "darwin":
                os.system(f'open "{folder}"')
            else:
                os.system(f'xdg-open "{folder}"')
        except Exception as e:
            messagebox.showerror("Open Folder Error", str(e))



    def set_status(self, text):
        self.after(0, lambda: self.progress_label.configure(text=text))

    def set_progress(self, fraction):
        self.after(0, lambda: self.progress_bar.set(max(0.0, min(1.0, fraction))))

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------
    def handle_login(self, force_reauth=False):
        if self.google_auth_in_progress:
            return
        if not get_credentials_path().is_file():
            messagebox.showerror(
                "Missing credentials",
                "credentials.json was not found. Put it next to the app resources before signing in to Google Drive.",
            )
            return
        self.google_auth_in_progress = True
        self.on_tab_changed()
        self.login_button.configure(state="disabled", text="Signing in\u2026")

        def task():
            try:
                self.set_status("Signing in\u2026 check your browser to finish Google auth.")
                creds = get_credentials(force_reauth=force_reauth)
                service = get_drive_service(creds)
                self.after(0, self._on_signed_in, creds, service)
            except Exception as e:
                self.after(0, self._on_google_sign_in_failed, e)

        threading.Thread(target=task, daemon=True).start()

    def sign_out_active_provider(self):
        if (
            self.link_download_running
            or self.google_auth_in_progress
            or self.dropbox_auth_in_progress
        ):
            messagebox.showwarning(
                "Operation in progress",
                "Wait for the current sign-in or download operation to finish.",
            )
            return

        if self.active_screen == "Google Drive":
            if not self.signed_in:
                return
            try:
                remove_provider_token("google")
            except Exception as exc:
                messagebox.showerror("Google Sign-out Error", str(exc))
                return
            self.creds = None
            self.service = None
            self.signed_in = False
            self.current_items = []
            self.folder_history.clear()
            self.current_folder_id = "root"
            self.current_folder_name = "My Drive"
            self._render_placeholder("Sign in with Google to browse your Drive.")
            self.breadcrumb_label.configure(text=self.current_folder_name)
            self.item_count_label.configure(text="")
        elif self.active_screen == "Dropbox Drive":
            if not self.dropbox_signed_in:
                return
            try:
                remove_provider_token("dropbox")
            except Exception as exc:
                messagebox.showerror("Dropbox Sign-out Error", str(exc))
                return
            self.dropbox_client = None
            self.dropbox_signed_in = False
            self.dropbox_current_items = []
            self.dropbox_folder_history.clear()
            self.dropbox_current_path = ""
            self.dropbox_current_folder_name = "Dropbox"
            self._render_dropbox_placeholder(
                "Sign in with Dropbox to browse your files."
            )
            self.dropbox_breadcrumb_label.configure(text=self.dropbox_current_folder_name)
            self.dropbox_item_count_label.configure(text="")
            if self.shared_link_provider == "dropbox":
                self.shared_link_loaded = False
                self.shared_link_url = ""
                self.shared_link_provider = None
                self.shared_link_files = []
                self.shared_link_folder_history.clear()
                self.shared_link_current_path = ""
                self.shared_link_item_picker.load_items([], FOLDER_MIME)
                self.shared_link_breadcrumb_label.configure(text="Shared Link")
                self.shared_link_item_count_label.configure(text="")
                self.dropbox_link_entry.delete(0, "end")
                self.dropbox_link_status.configure(text="")
        else:
            return

        self.on_tab_changed()
        self.set_status("Signed out")

    def _on_signed_in(self, creds, service):
        self.google_auth_in_progress = False
        self.creds = creds
        self.service = service
        self.signed_in = True
        self.cancel_button.configure(state="disabled")
        self.on_tab_changed()
        self.set_status("Ready")
        threading.Thread(target=self.load_files, daemon=True).start()

    def _on_google_sign_in_failed(self, error):
        self.google_auth_in_progress = False
        self.on_tab_changed()
        self.set_status("Sign-in failed")
        messagebox.showerror("Login Error", str(error))

    def handle_dropbox_login(self):
        if self.dropbox_auth_in_progress:
            return
        try:
            app_key = get_dropbox_app_key()
        except Exception as exc:
            messagebox.showerror("Dropbox Settings Error", str(exc))
            return
        if not app_key:
            messagebox.showwarning(
                "Dropbox app key required",
                "Add the Dropbox API app key to the dropbox_app_key field in credentials.json. "
                "Copy credentials.example.json as your starting point.",
            )
            return

        self.dropbox_auth_in_progress = True
        self.on_tab_changed()
        self.login_button.configure(state="disabled", text="Signing in to Dropbox\u2026")

        def task():
            try:
                client = DropboxClient(app_key)
                self.after(0, self._on_dropbox_signed_in, client)
            except Exception as exc:
                self.after(
                    0,
                    self._on_dropbox_sign_in_failed,
                    exc,
                    "Dropbox Login Error",
                )

        threading.Thread(target=task, daemon=True).start()

    def handle_dropbox_reauthorize(self):
        if self.dropbox_auth_in_progress:
            return
        try:
            app_key = get_dropbox_app_key()
        except Exception as exc:
            messagebox.showerror("Dropbox Settings Error", str(exc))
            return
        if not app_key:
            messagebox.showwarning(
                "Dropbox app key required",
                "Add the Dropbox API app key to the dropbox_app_key field in credentials.json.",
            )
            return

        self.dropbox_auth_in_progress = True
        self.on_tab_changed()
        self.login_button.configure(state="disabled", text="Reconnecting to Dropbox\u2026")

        def task():
            try:
                client = DropboxClient(app_key, reauthorize=True)
                self.after(0, self._on_dropbox_signed_in, client)
            except Exception as exc:
                self.after(
                    0,
                    self._on_dropbox_sign_in_failed,
                    exc,
                    "Dropbox Reconnection Error",
                )

        threading.Thread(target=task, daemon=True).start()

    def _on_dropbox_signed_in(self, client):
        self.dropbox_auth_in_progress = False
        self.dropbox_client = client
        self.dropbox_signed_in = True
        self.on_tab_changed()
        self._load_dropbox_files()

    def _on_dropbox_sign_in_failed(self, error, title):
        self.dropbox_auth_in_progress = False
        self.on_tab_changed()
        self.set_status("Dropbox sign-in failed")
        messagebox.showerror(title, str(error))

    # ------------------------------------------------------------------
    # Browsing
    # ------------------------------------------------------------------
    def load_files(self):
        self.search_mode = False
        if not self.service:
            return

        try:
            self.current_items = list_folder(self.service, self.current_folder_id)
            self.search_mode = False

            def update_ui():
                self.item_picker.load_items(self.current_items, FOLDER_MIME)
                self.breadcrumb_label.configure(text=self.current_folder_name)

                if hasattr(self, "search_entry"):
                    self.search_entry.delete(0, "end")

                count = len(self.current_items)
                self.item_count_label.configure(
                    text=f"{count} item{'s' if count != 1 else ''}"
                )

            self.after(0, update_ui)
            self.set_status(f"Loaded {len(self.current_items)} items from {self.current_folder_name}")
        except Exception as e:
            self.set_status("Failed to load files")
            self.after(0, lambda e=e: messagebox.showerror("Load Error", str(e)))

    def run_search(self):
        self.search_after_id = None
        query = self.search_entry.get().strip()

        if not query:
            self.search_mode = False
            self.item_picker.load_items(self.current_items, FOLDER_MIME)
            self.breadcrumb_label.configure(text=self.current_folder_name)
            self.item_count_label.configure(
                text=f"{len(self.current_items)} item{'s' if len(self.current_items) != 1 else ''}"
            )
            return

        if len(query) < 3:
            return

        self.last_search_query = query
        self.set_status(f"Searching for '{query}'...")

        def task(expected_query=query):
            try:
                results = search_drive(self.service, expected_query)

                def update_ui():
                    if self.search_entry.get().strip() != expected_query:
                        return

                    self.search_mode = True
                    self.item_picker.load_items(results, FOLDER_MIME)
                    self.breadcrumb_label.configure(text=f"Search results for: {expected_query}")
                    self.item_count_label.configure(
                        text=f"{len(results)} result{'s' if len(results) != 1 else ''}"
                    )
                    self.set_status(f"Found {len(results)} matching items")

                self.after(0, update_ui)

            except Exception as e:
                self.after(0, lambda e=e: messagebox.showerror("Search Error", str(e)))

        threading.Thread(target=task, daemon=True).start()

    def on_search_change(self, event=None):
        if self.search_after_id:
            self.after_cancel(self.search_after_id)

        self.search_after_id = self.after(350, self.run_search)

    def load_dropbox_files(self):
        if not self.dropbox_client:
            return
        self.dropbox_search_mode = False
        self.set_status(f"Loading {self.dropbox_current_folder_name} from Dropbox\u2026")
        self._load_dropbox_files()

    def _load_dropbox_files(self):
        client = self.dropbox_client
        path = self.dropbox_current_path
        folder_name = self.dropbox_current_folder_name
        if not client:
            return

        def task():
            try:
                items = client.list_folder(path)

                def update_ui():
                    if client is not self.dropbox_client or path != self.dropbox_current_path:
                        return
                    self.dropbox_current_items = items
                    self.dropbox_search_mode = False
                    self.dropbox_item_picker.load_items(items, FOLDER_MIME)
                    self.dropbox_breadcrumb_label.configure(text=folder_name)
                    self.dropbox_search_entry.delete(0, "end")
                    count = len(items)
                    self.dropbox_item_count_label.configure(
                        text=f"{count} item{'s' if count != 1 else ''}"
                    )
                    self.set_status(f"Loaded {count} items from Dropbox")

                self.after(0, update_ui)
            except Exception as exc:
                self.after(
                    0,
                    lambda exc=exc: messagebox.showerror("Dropbox Load Error", str(exc)),
                )
                self.set_status("Failed to load Dropbox files")

        threading.Thread(target=task, daemon=True).start()

    def run_dropbox_search(self):
        self.dropbox_search_after_id = None
        query = self.dropbox_search_entry.get().strip()
        if not query:
            self.dropbox_search_mode = False
            self.dropbox_item_picker.load_items(self.dropbox_current_items, FOLDER_MIME)
            self.dropbox_breadcrumb_label.configure(text=self.dropbox_current_folder_name)
            self.dropbox_item_count_label.configure(
                text=f"{len(self.dropbox_current_items)} item"
                f"{'s' if len(self.dropbox_current_items) != 1 else ''}"
            )
            return
        if len(query) < 3 or not self.dropbox_client:
            return

        client = self.dropbox_client
        self.set_status(f"Searching Dropbox for '{query}'\u2026")

        def task():
            try:
                results = client.search(query)

                def update_ui():
                    if client is not self.dropbox_client or self.dropbox_search_entry.get().strip() != query:
                        return
                    self.dropbox_search_mode = True
                    self.dropbox_item_picker.load_items(results, FOLDER_MIME)
                    self.dropbox_breadcrumb_label.configure(text=f"Search results for: {query}")
                    self.dropbox_item_count_label.configure(
                        text=f"{len(results)} result{'s' if len(results) != 1 else ''}"
                    )
                    self.set_status(f"Found {len(results)} Dropbox matches")

                self.after(0, update_ui)
            except Exception as exc:
                self.after(
                    0,
                    lambda exc=exc: messagebox.showerror("Dropbox Search Error", str(exc)),
                )

        threading.Thread(target=task, daemon=True).start()

    def on_dropbox_search_change(self, event=None):
        if self.dropbox_search_after_id:
            self.after_cancel(self.dropbox_search_after_id)
        self.dropbox_search_after_id = self.after(350, self.run_dropbox_search)

    def open_dropbox_folder(self, folder_item):
        self.dropbox_folder_history.append(
            (self.dropbox_current_path, self.dropbox_current_folder_name)
        )
        self.dropbox_current_path = folder_item["id"]
        self.dropbox_current_folder_name = folder_item["name"]
        self.dropbox_back_button.configure(state="normal")
        self.load_dropbox_files()

    def go_back_dropbox(self):
        if not self.dropbox_folder_history:
            return
        self.dropbox_current_path, self.dropbox_current_folder_name = (
            self.dropbox_folder_history.pop()
        )
        self.dropbox_breadcrumb_label.configure(text=self.dropbox_current_folder_name)
        self.dropbox_back_button.configure(
            state="normal" if self.dropbox_folder_history else "disabled"
        )
        self.load_dropbox_files()

    def open_folder(self, folder_item):
        if not self.search_mode:
            self.folder_history.append((self.current_folder_id, self.current_folder_name))
        else:
            self.folder_history.append((self.current_folder_id, self.current_folder_name))

        self.current_folder_id = folder_item["id"]
        self.current_folder_name = folder_item["name"]
        self.back_button.configure(state="normal")
        self.load_files()

    def go_back(self):
        if not self.folder_history:
            return

        self.current_folder_id, self.current_folder_name = self.folder_history.pop()
        self.breadcrumb_label.configure(text=self.current_folder_name)

        if not self.folder_history:
            self.back_button.configure(state="disabled")

        self.load_files()

    def select_all_items(self):
        self.item_picker.select_all()

    def clear_items(self):
        self.item_picker.clear_all()

    def on_selection_changed(self):
        if self.active_screen == "Shared Link":
            self._selection_calc_gen += 1
            selected = self.shared_link_item_picker.get_selected_items()
            count = len(selected)
            self.selection_count_label.configure(
                text=f"{count} item{'s' if count != 1 else ''} selected"
                if count
                else "No items selected"
            )
            self.selection_size_label.configure(text="")
            self.download_button.configure(
                state=(
                    "normal"
                    if self.shared_link_loaded
                    and count
                    and not self.link_download_running
                    else "disabled"
                )
            )
            return

        picker = (
            self.dropbox_item_picker
            if self.active_screen == "Dropbox Drive"
            else self.item_picker
        )
        selected = picker.get_selected_items()
        count = len(selected)

        self._selection_calc_gen += 1
        gen = self._selection_calc_gen

        if count == 0:
            self.selection_count_label.configure(text="No items selected")
            self.selection_size_label.configure(text="")
            return

        self.selection_count_label.configure(
            text=f"{count} item{'s' if count != 1 else ''} selected"
        )

        if self.active_screen == "Dropbox Drive" and self.dropbox_client:
            self.selection_size_label.configure(text="Calculating size\u2026")
            threading.Thread(
                target=self._calc_dropbox_selection_size,
                args=(selected, gen),
                daemon=True,
            ).start()
            return
        if not self.service:
            self.selection_size_label.configure(text="")
            return

        self.selection_size_label.configure(text="Calculating size\u2026")
        threading.Thread(target=self._calc_selection_size, args=(selected, gen), daemon=True).start()

    def _calc_dropbox_selection_size(self, items, gen):
        try:
            result = estimate_dropbox_selection_size(
                self.dropbox_client,
                items,
                cancel_check=lambda: gen != self._selection_calc_gen,
            )
        except Exception:
            if gen == self._selection_calc_gen:
                self.after(
                    0,
                    lambda: self.selection_size_label.configure(text="Size unavailable"),
                )
            return
        if gen != self._selection_calc_gen:
            return
        text = f"\u2248 {format_bytes(result['bytes'])}"
        self.after(0, lambda: self.selection_size_label.configure(text=text))

    def _calc_selection_size(self, items, gen):
        try:
            result = estimate_selection_size(
                self.service, items, cancel_check=lambda: gen != self._selection_calc_gen
            )
        except Exception:
            if gen == self._selection_calc_gen:
                self.after(0, lambda: self.selection_size_label.configure(text="Size unavailable"))
            return

        if gen != self._selection_calc_gen:
            return  # selection changed again before this finished — discard

        text = f"\u2248 {format_bytes(result['bytes'])}"
        if result["unsized"]:
            noun = "Google Doc" if result["unsized"] == 1 else "Google Docs"
            text += f"  (+{result['unsized']} {noun} not sized)"

        self.after(0, lambda: self.selection_size_label.configure(text=text))

    # ------------------------------------------------------------------
    # Downloading
    # ------------------------------------------------------------------
    def report_progress(self, name, percent):
        self.set_status(f"Downloading {name}\u2026 {percent}%")
        self.set_progress(percent / 100)

    def report_shared_link_progress(self, name, percent):
        self.report_progress(name, percent)
        self.after(
            0,
            lambda: self.dropbox_link_status.configure(
                text=f"Downloading {name}\u2026 {percent}%"
            ),
        )

    def download_selected(self):
        if self.active_screen == "Dropbox Drive":
            self._download_dropbox_selected()
        elif self.active_screen == "Google Drive":
            self._download_google_selected()
        elif self.active_screen == "Shared Link":
            self._download_shared_selected()

    def _download_google_selected(self):
        selected_items = self.item_picker.get_selected_items()

        if not selected_items:
            messagebox.showwarning("No selection", "Select at least one file or folder.")
            return

        output_folder = self.path_entry.get().strip()
        if not output_folder:
            messagebox.showwarning("No destination", "Choose an SSD folder first.")
            return
        if not os.path.isdir(output_folder):
            messagebox.showerror(
                "Destination not found",
                "The destination folder is not available. Check that the external drive is mounted.",
            )
            return

        self.cancel_requested = False
        self.download_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")

        def task():
            downloaded = 0
            skipped = 0
            failed = 0
            cancelled = 0
            errors = []

            total = len(selected_items)

            for idx, item in enumerate(selected_items, start=1):
                if self.cancel_requested:
                    cancelled += 1
                    break

                self.set_status(f"Processing {idx}/{total}: {item['name']}")
                self.set_progress(0)

                try:
                    if item["mimeType"] == FOLDER_MIME:
                        folder_stats = download_folder_recursive(
                            self.service,
                            item["id"],
                            item["name"],
                            output_folder,
                            progress_callback=self.report_progress,
                            conflict_mode=self.conflict_mode,
                            cancel_check=lambda: self.cancel_requested,
                        )
                        downloaded += folder_stats["downloaded"]
                        skipped += folder_stats["skipped"]
                        failed += folder_stats["failed"]

                    else:
                        result = download_file(
                            self.service,
                            item["id"],
                            item["name"],
                            output_folder,
                            item.get("mimeType"),
                            progress_callback=self.report_progress,
                            conflict_mode=self.conflict_mode,
                            cancel_check=lambda: self.cancel_requested,
                        )

                        if result["status"] == "downloaded":
                            downloaded += 1
                        elif result["status"] == "skipped":
                            skipped += 1
                        elif result["status"] == "cancelled":
                            cancelled += 1
                            break

                except Exception as e:
                    failed += 1
                    errors.append(f"{item['name']}: {e}")

            if not self.cancel_requested:
                self.set_progress(1)

            summary = (
                f"Downloaded: {downloaded}\n"
                f"Skipped: {skipped}\n"
                f"Failed: {failed}\n"
                f"Cancelled: {cancelled}"
            )

            if self.cancel_requested:
                self.set_status("Download cancelled")
            elif failed > 0:
                self.set_status("Download finished with some errors")
            else:
                self.set_status("Download complete")

            self.after(0, lambda: messagebox.showinfo("Download summary", summary))

            if errors:
                error_text = "\n".join(errors[:10])
                self.after(
                    0,
                    lambda: messagebox.showwarning("Some items failed", error_text)
                )

            self.after(0, self._finish_download_ui)

        threading.Thread(target=task, daemon=True).start()

    def _download_dropbox_selected(self):
        selected_items = self.dropbox_item_picker.get_selected_items()
        if not selected_items:
            messagebox.showwarning("No selection", "Select at least one file or folder.")
            return

        output_folder = self.path_entry.get().strip()
        if not output_folder:
            messagebox.showwarning("No destination", "Choose an SSD folder first.")
            return
        if not os.path.isdir(output_folder):
            messagebox.showerror(
                "Destination not found",
                "The destination folder is not available. Check that the external drive is mounted.",
            )
            return

        self.cancel_requested = False
        self.download_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")

        def task():
            downloaded = 0
            skipped = 0
            failed = 0
            cancelled = 0
            errors = []
            total = len(selected_items)

            for idx, item in enumerate(selected_items, start=1):
                if self.cancel_requested:
                    cancelled += 1
                    break
                self.set_status(f"Processing {idx}/{total}: {item['name']}")
                self.set_progress(0)
                try:
                    if item["mimeType"] == FOLDER_MIME:
                        folder_stats = download_dropbox_folder_recursive(
                            self.dropbox_client,
                            item["id"],
                            item["name"],
                            output_folder,
                            progress_callback=self.report_progress,
                            conflict_mode=self.conflict_mode,
                            cancel_check=lambda: self.cancel_requested,
                        )
                        downloaded += folder_stats["downloaded"]
                        skipped += folder_stats["skipped"]
                        failed += folder_stats["failed"]
                        errors.extend(folder_stats["errors"])
                    else:
                        result = self.dropbox_client.download_file(
                            item["id"],
                            item["name"],
                            output_folder,
                            progress_callback=self.report_progress,
                            conflict_mode=self.conflict_mode,
                            cancel_check=lambda: self.cancel_requested,
                        )
                        if result["status"] == "downloaded":
                            downloaded += 1
                        elif result["status"] == "skipped":
                            skipped += 1
                        elif result["status"] == "cancelled":
                            cancelled += 1
                            break
                except Exception as exc:
                    failed += 1
                    errors.append(f"{item['name']}: {exc}")

            if not self.cancel_requested:
                self.set_progress(1)
            summary = (
                f"Downloaded: {downloaded}\n"
                f"Skipped: {skipped}\n"
                f"Failed: {failed}\n"
                f"Cancelled: {cancelled}"
            )
            if self.cancel_requested:
                self.set_status("Download cancelled")
            elif failed:
                self.set_status("Download finished with some errors")
            else:
                self.set_status("Download complete")
            self.after(0, lambda: messagebox.showinfo("Download summary", summary))
            if errors:
                error_text = "\n".join(errors[:10])
                self.after(
                    0,
                    lambda: messagebox.showwarning("Some items failed", error_text),
                )
            self.after(0, self._finish_download_ui)

        threading.Thread(target=task, daemon=True).start()

    def load_shared_link(self, event=None, path=None, folder_name=None):
        if self.link_download_running:
            return
        if self.shared_link_load_after_id:
            self.after_cancel(self.shared_link_load_after_id)
            self.shared_link_load_after_id = None
        link = self.dropbox_link_entry.get().strip()
        if not link:
            messagebox.showwarning(
                "No link",
                "Paste a shareable Google Drive or Dropbox link in the sidebar first.",
            )
            return
        if link != self.shared_link_url:
            path = ""
            folder_name = None
            self.shared_link_folder_history.clear()
        if path is None:
            path = self.shared_link_current_path
        self.link_download_running = True
        self.dropbox_link_entry.configure(state="disabled")
        self.download_button.configure(state="disabled")
        self.dropbox_link_status.configure(text="Loading shared link contents\u2026")
        self.set_status("Loading shared link contents\u2026")

        def task():
            try:
                result = list_shared_link(
                    link,
                    dropbox_client=self.dropbox_client,
                    path=path,
                )
                self.after(
                    0,
                    lambda: self._on_shared_link_loaded(link, folder_name, result),
                )
            except Exception as exc:
                self.after(
                    0,
                    lambda exc=exc: self._on_shared_link_load_failed(link, exc),
                )

        threading.Thread(target=task, daemon=True).start()

    def _on_shared_link_loaded(self, link, folder_name, result):
        self.link_download_running = False
        self.dropbox_link_entry.configure(state="normal")
        if self.dropbox_link_entry.get().strip() != link:
            self.dropbox_link_status.configure(text="Link changed; load it again.")
            self.on_tab_changed()
            return
        self.shared_link_url = link
        self.shared_link_provider = result["provider"]
        self.shared_link_files = result["files"]
        self.shared_link_current_path = result["path"]
        self.shared_link_current_folder_name = folder_name or result["name"]
        self.shared_link_loaded = True
        self.shared_link_item_picker.load_items(result["items"], FOLDER_MIME)
        self.shared_link_breadcrumb_label.configure(
            text=self.shared_link_current_folder_name
        )
        count = len(result["items"])
        self.shared_link_item_count_label.configure(
            text=f"{count} item{'s' if count != 1 else ''}"
        )
        self.dropbox_link_status.configure(
            text=f"Loaded {count} item{'s' if count != 1 else ''} from "
            f"{result['provider'].title()}."
        )
        self.set_status(f"Loaded {count} shared-link items")
        self.on_tab_changed()

    def _on_shared_link_load_failed(self, link, error):
        self.link_download_running = False
        self.dropbox_link_entry.configure(state="normal")
        self.shared_link_loaded = False
        if self.dropbox_link_entry.get().strip() == link:
            self.shared_link_item_picker.load_items([], FOLDER_MIME)
            self.shared_link_item_count_label.configure(text="")
            self.shared_link_breadcrumb_label.configure(text="Shared Link")
            self.shared_link_folder_history.clear()
            self.shared_link_current_path = ""
            self.shared_link_files = []
            self.dropbox_link_status.configure(text=f"Could not load shared link: {error}")
            self.set_status("Failed to load shared link")
            messagebox.showerror("Shared Link Error", str(error))
        self.on_tab_changed()

    def open_shared_link_folder(self, folder_item):
        self.shared_link_folder_history.append(
            (self.shared_link_current_path, self.shared_link_current_folder_name)
        )
        self.shared_link_current_path = (
            folder_item["relative_path"]
            if self.shared_link_provider == "google"
            else folder_item["id"]
        )
        self.shared_link_current_folder_name = folder_item["name"]
        self.load_shared_link(
            path=self.shared_link_current_path,
            folder_name=self.shared_link_current_folder_name,
        )

    def go_back_shared_link(self):
        if not self.shared_link_folder_history:
            return
        self.shared_link_current_path, self.shared_link_current_folder_name = (
            self.shared_link_folder_history.pop()
        )
        self.load_shared_link(
            path=self.shared_link_current_path,
            folder_name=self.shared_link_current_folder_name,
        )

    def _download_shared_selected(self):
        selected_items = self.shared_link_item_picker.get_selected_items()
        if not selected_items:
            messagebox.showwarning("No selection", "Select at least one file or folder.")
            return

        output_folder = self.path_entry.get().strip()
        if not output_folder:
            messagebox.showwarning("No destination", "Choose a destination folder first.")
            return
        if not os.path.isdir(output_folder):
            messagebox.showerror(
                "Destination not found",
                "The destination folder is not available. Check that the external drive is mounted.",
            )
            return

        self.cancel_requested = False
        self.link_download_running = True
        self.dropbox_link_entry.configure(state="disabled")
        self.download_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.dropbox_link_status.configure(text="Downloading selected shared-link items\u2026")

        def task():
            try:
                stats = download_shared_items(
                    self.shared_link_url,
                    self.shared_link_provider,
                    selected_items,
                    output_folder,
                    dropbox_client=self.dropbox_client,
                    google_files=self.shared_link_files,
                    progress_callback=self.report_shared_link_progress,
                    conflict_mode=self.conflict_mode,
                    cancel_check=lambda: self.cancel_requested,
                )
                summary = (
                    f"Downloaded: {stats['downloaded']}\n"
                    f"Skipped: {stats['skipped']}\n"
                    f"Failed: {stats['failed']}\n"
                    f"Cancelled: {'Yes' if self.cancel_requested else 'No'}"
                )
                if stats["failed"]:
                    self.set_status("Shared-link download finished with errors")
                elif self.cancel_requested:
                    self.set_status("Shared-link download cancelled")
                else:
                    self.set_status("Shared-link download complete")
                self.after(
                    0,
                    lambda: self.dropbox_link_status.configure(
                        text=(
                            f"Downloaded {stats['downloaded']}, "
                            f"skipped {stats['skipped']}, failed {stats['failed']}."
                        )
                    ),
                )
                self.after(
                    0,
                    lambda: messagebox.showinfo("Download summary", summary),
                )
                if stats["errors"]:
                    error_text = "\n".join(stats["errors"][:10])
                    self.after(
                        0,
                        lambda: messagebox.showwarning("Some items failed", error_text),
                    )
            except Exception as exc:
                self.after(
                    0,
                    lambda exc=exc: self.dropbox_link_status.configure(
                        text=f"Download failed: {exc}"
                    ),
                )
                self.after(
                    0,
                    lambda exc=exc: messagebox.showerror(
                        "Shared Link Download Error", str(exc)
                    ),
                )
                self.set_status("Shared-link download failed")
            finally:
                self.after(0, self._finish_download_ui)

        threading.Thread(target=task, daemon=True).start()

    def _finish_download_ui(self):
        self.link_download_running = False
        self.dropbox_link_entry.configure(state="normal")
        self.on_tab_changed()
        self.cancel_button.configure(state="disabled")

    def cancel_download(self):
        self.cancel_requested = True
        self.set_status("Cancelling download...")

    

if __name__ == "__main__":
    app = DriveApp()
    app.mainloop()