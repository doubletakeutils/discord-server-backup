"""Colour palettes for the Tk front-end.

Every palette carries the full set of colours the UI needs, so switching is a
pure re-style: no widget is rebuilt and no state is lost. The Tk theme is
forced to ``clam`` because the native Windows themes ignore background colours,
which would silently disable everything below.

Palettes are ordered; the header slider walks this list by index, so ``dark``
first and the neon variants after it.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

DEFAULT = "dark"

# semantic pill colours, shared by the neon palettes
_OK = "#22c55e"
_WARN = "#f59e0b"
_ERROR = "#ef4444"
_RUN = "#2563eb"


def _pills(idle_bg: str, idle_fg: str) -> Dict[str, Tuple[str, str]]:
    return {
        "idle": (idle_bg, idle_fg),
        "running": (_RUN, "#ffffff"),
        "ok": (_OK, "#06120a"),
        "warn": (_WARN, "#1a1206"),
        "error": (_ERROR, "#ffffff"),
    }


PALETTES: Dict[str, Dict[str, object]] = {
    "dark": {
        "label": "Dark",
        "kind": "dark",
        "window": "#12141a",
        "panel": "#1a1d24",
        "panel_alt": "#232733",
        "border": "#2f3440",
        "text": "#e6e8ee",
        "muted": "#9aa3b2",
        "accent": "#4f8cff",
        "accent_text": "#08122a",
        "accent_hover": "#3f7bf0",
        "log_bg": "#0e1015",
        "log_fg": "#d7dbe3",
        "select_bg": "#2c4a7c",
        "select_fg": "#f2f6ff",
        "ok": "#15803d",
        "warn": "#b45309",
        "error": "#b91c1c",
        "pills": {
            "idle": ("#4b5563", "#ffffff"),
            "running": ("#1d4ed8", "#ffffff"),
            "ok": ("#15803d", "#ffffff"),
            "warn": ("#b45309", "#ffffff"),
            "error": ("#b91c1c", "#ffffff"),
        },
    },
    "neon-green": {
        "label": "Neon Green",
        "kind": "neon",
        "window": "#060a08",
        "panel": "#0b1310",
        "panel_alt": "#122019",
        "border": "#1d3b2c",
        "text": "#d8ffe8",
        "muted": "#7fbf9c",
        "accent": "#39ff14",
        "accent_text": "#04170a",
        "accent_hover": "#63ff4a",
        "log_bg": "#040807",
        "log_fg": "#c6ffd8",
        "select_bg": "#1d6b34",
        "select_fg": "#eaffef",
        "ok": "#39ff14",
        "warn": "#ffd23f",
        "error": "#ff5c5c",
        "pills": _pills("#39ff14", "#04170a"),
    },
    "neon-cyan": {
        "label": "Neon Cyan",
        "kind": "neon",
        "window": "#04090f",
        "panel": "#0a141c",
        "panel_alt": "#0f2130",
        "border": "#1b3a4d",
        "text": "#d6f6ff",
        "muted": "#7fb8cc",
        "accent": "#00e5ff",
        "accent_text": "#03151a",
        "accent_hover": "#4df0ff",
        "log_bg": "#030709",
        "log_fg": "#bfeeff",
        "select_bg": "#0e5f74",
        "select_fg": "#e8fbff",
        "ok": "#2cf0c0",
        "warn": "#ffcf4d",
        "error": "#ff5f8f",
        "pills": _pills("#00e5ff", "#03151a"),
    },
    "neon-magenta": {
        "label": "Neon Magenta",
        "kind": "neon",
        "window": "#0a040c",
        "panel": "#150a19",
        "panel_alt": "#22102a",
        "border": "#43224f",
        "text": "#ffe0fb",
        "muted": "#c48fbb",
        "accent": "#ff2bd6",
        "accent_text": "#1a0316",
        "accent_hover": "#ff62e2",
        "log_bg": "#080309",
        "log_fg": "#ffd6f8",
        "select_bg": "#7a1563",
        "select_fg": "#fff0fc",
        "ok": "#4dffb8",
        "warn": "#ffcc55",
        "error": "#ff4d6d",
        "pills": _pills("#ff2bd6", "#1a0316"),
    },
    "neon-violet": {
        "label": "Neon Violet",
        "kind": "neon",
        "window": "#07050d",
        "panel": "#100c1a",
        "panel_alt": "#191326",
        "border": "#332a4d",
        "text": "#eae2ff",
        "muted": "#a894cc",
        "accent": "#b168ff",
        "accent_text": "#12041f",
        "accent_hover": "#c48bff",
        "log_bg": "#050409",
        "log_fg": "#e2d6ff",
        "select_bg": "#4a2a80",
        "select_fg": "#f4edff",
        "ok": "#5cf2b4",
        "warn": "#ffcc66",
        "error": "#ff5f8f",
        "pills": _pills("#b168ff", "#12041f"),
    },
    "neon-amber": {
        "label": "Neon Amber",
        "kind": "neon",
        "window": "#0a0703",
        "panel": "#14100a",
        "panel_alt": "#201a10",
        "border": "#3d321c",
        "text": "#fff3d6",
        "muted": "#c2ab7c",
        "accent": "#ffb000",
        "accent_text": "#1a1003",
        "accent_hover": "#ffc433",
        "log_bg": "#080603",
        "log_fg": "#ffe9bd",
        "select_bg": "#6b4a0a",
        "select_fg": "#fff6e0",
        "ok": "#7dff9b",
        "warn": "#ffd15c",
        "error": "#ff6b5c",
        "pills": _pills("#ffb000", "#1a1003"),
    },
}

ORDER: List[str] = list(PALETTES)


def get(name: object) -> Dict[str, object]:
    """Palette for ``name``, falling back to the default for unknown values."""
    if isinstance(name, str) and name in PALETTES:
        return PALETTES[name]
    return PALETTES[DEFAULT]


def key_of(name: object) -> str:
    """Normalise ``name`` to a palette key that exists."""
    return name if isinstance(name, str) and name in PALETTES else DEFAULT


def label_of(name: object) -> str:
    return str(get(name)["label"])


def pills(name: object) -> Dict[str, Tuple[str, str]]:
    return get(name)["pills"]  # type: ignore[return-value]


def style_ttk(style: object, name: object) -> None:
    """Apply a palette to a ``ttk.Style`` (clam theme required)."""
    pal = get(name)
    window = pal["window"]
    panel = pal["panel"]
    alt = pal["panel_alt"]
    border = pal["border"]
    text = pal["text"]
    muted = pal["muted"]
    accent = pal["accent"]
    accent_text = pal["accent_text"]
    hover = pal["accent_hover"]
    error = pal["error"]

    style.configure(".", background=window, foreground=text, fieldbackground=panel, bordercolor=border)
    style.configure(".", focuscolor=accent, selectbackground=pal["select_bg"], selectforeground=pal["select_fg"])

    for frame in ("TFrame", "TNotebook", "TLabelframe"):
        style.configure(frame, background=window, bordercolor=border, lightcolor=window, darkcolor=window)
    style.configure("TLabelframe", borderwidth=1, relief="solid")
    style.configure("TLabelframe.Label", background=window, foreground=text)
    style.configure("Card.TLabelframe", background=window, bordercolor=border, borderwidth=1, relief="solid")
    style.configure("Card.TLabelframe.Label", background=window, foreground=accent)
    style.configure("TLabel", background=window, foreground=text)
    style.configure("Hint.TLabel", background=window, foreground=muted)
    style.configure("Detail.TLabel", background=window, foreground=text)
    style.configure("Status.TLabel", background=window, foreground=muted)

    style.configure(
        "TButton",
        background=panel,
        foreground=text,
        bordercolor=border,
        lightcolor=panel,
        darkcolor=panel,
        focuscolor=accent,
    )
    style.map(
        "TButton",
        background=[("disabled", panel), ("pressed", alt), ("active", alt)],
        foreground=[("disabled", muted)],
        bordercolor=[("focus", accent), ("active", accent)],
    )
    style.configure(
        "Accent.TButton",
        background=accent,
        foreground=accent_text,
        bordercolor=accent,
        lightcolor=accent,
        darkcolor=accent,
    )
    style.map(
        "Accent.TButton",
        background=[("disabled", alt), ("pressed", hover), ("active", hover)],
        foreground=[("disabled", muted)],
    )

    style.configure("TCheckbutton", background=window, foreground=text, focuscolor=accent)
    style.map(
        "TCheckbutton",
        background=[("active", window)],
        foreground=[("disabled", muted), ("active", accent)],
        indicatorcolor=[("selected", accent), ("!selected", alt)],
        bordercolor=[("!selected", muted), ("selected", accent)],
        lightcolor=[("!selected", muted)],
        darkcolor=[("!selected", muted)],
    )
    style.configure("TRadiobutton", background=window, foreground=text, focuscolor=accent)
    style.map(
        "TRadiobutton",
        background=[("active", window)],
        foreground=[("disabled", muted), ("active", accent)],
        indicatorcolor=[("selected", accent), ("!selected", alt)],
        bordercolor=[("!selected", muted), ("selected", accent)],
        lightcolor=[("!selected", muted)],
        darkcolor=[("!selected", muted)],
    )
    style.configure("Danger.TCheckbutton", background=window, foreground=error, focuscolor=error)
    style.map(
        "Danger.TCheckbutton",
        background=[("active", window)],
        foreground=[("disabled", muted), ("active", error)],
        indicatorcolor=[("selected", error), ("!selected", alt)],
        bordercolor=[("!selected", muted), ("selected", error)],
        lightcolor=[("!selected", muted)],
        darkcolor=[("!selected", muted)],
    )

    style.configure(
        "TEntry",
        fieldbackground=panel,
        foreground=text,
        bordercolor=border,
        insertcolor=accent,
        lightcolor=border,
        darkcolor=border,
        selectbackground=pal["select_bg"],
        selectforeground=pal["select_fg"],
    )
    style.map("TEntry", bordercolor=[("focus", accent)], lightcolor=[("focus", accent)], darkcolor=[("focus", accent)])

    style.configure(
        "TSpinbox",
        fieldbackground=panel,
        foreground=text,
        background=panel,
        arrowcolor=accent,
        bordercolor=border,
        insertcolor=accent,
    )
    style.map("TSpinbox", bordercolor=[("focus", accent)], arrowcolor=[("active", hover)])

    style.configure(
        "TCombobox",
        fieldbackground=panel,
        background=panel,
        foreground=text,
        arrowcolor=accent,
        bordercolor=border,
        lightcolor=border,
        darkcolor=border,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", panel)],
        foreground=[("readonly", text)],
        bordercolor=[("focus", accent)],
    )

    style.configure("TNotebook", background=window, tabmargins=(0, 4, 0, 0))
    style.configure("TNotebook.Tab", background=panel, foreground=muted, padding=(14, 6), bordercolor=border)
    style.map(
        "TNotebook.Tab",
        background=[("selected", window), ("active", alt)],
        foreground=[("selected", accent), ("active", text)],
        bordercolor=[("selected", accent)],
    )

    style.configure(
        "TProgressbar",
        background=accent,
        troughcolor=panel,
        bordercolor=border,
        lightcolor=accent,
        darkcolor=accent,
        thickness=14,
    )

    style.configure(
        "Treeview",
        background=panel,
        fieldbackground=panel,
        foreground=text,
        bordercolor=border,
        lightcolor=panel,
        darkcolor=panel,
        rowheight=22,
    )
    style.map("Treeview", background=[("selected", pal["select_bg"])], foreground=[("selected", pal["select_fg"])])
    style.configure("Treeview.Heading", background=alt, foreground=accent, bordercolor=border, relief="flat")
    style.map("Treeview.Heading", background=[("active", panel_alt(alt))])

    for bar in ("TScrollbar", "Vertical.TScrollbar", "Horizontal.TScrollbar"):
        style.configure(bar, background=alt, troughcolor=window, bordercolor=window, arrowcolor=muted)
        style.map(bar, background=[("active", accent), ("pressed", accent)])


def panel_alt(colour: str) -> str:
    """Slightly lighten a hex colour, used for hover states."""
    try:
        value = colour.lstrip("#")
        red, green, blue = (int(value[i : i + 2], 16) for i in (0, 2, 4))
    except (ValueError, IndexError):  # pragma: no cover - defensive
        return colour
    step = 12
    return "#%02x%02x%02x" % tuple(min(255, c + step) for c in (red, green, blue))
