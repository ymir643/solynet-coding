from textual.theme import Theme

CATHEDRAL_THEME = Theme(
    name="solynet-cathedral",
    primary="#BE123C",      # Dried Crimson (caret, active dots, focus rule)
    secondary="#71717A",    # Ash Iron (muted chrome, dividers)
    warning="#D4A054",      # Tarnished Brass (warnings, >=75% context)
    error="#E11D48",        # Blood Crimson (errors, diff removals)
    success="#6BA884",      # Muted Sage (passes, diff additions)
    accent="#8BA4B4",       # Cold Steel (paths, @mentions)
    foreground="#E4DFD7",   # Warm Bone (primary readable prose)
    background="#09090C",   # Obsidian Void (quiet terminal canvas)
    surface="#111116",      # Elevated Strip (user prompt rows, modals)
    panel="#17171E",        # Popup Surface (upward / and @ menus)
    dark=True,
    variables={
        "text-muted": "#71717A",
        "border-iron": "#24242D",
        "border-crimson": "#881337",
        "branch-line": "#52525B",
        "block-cursor-foreground": "#09090C",
        "block-cursor-background": "#E4DFD7",
        "input-selection-background": "#88133755",
    },
)

THEME_VARIABLE_DEFAULTS = {
    "text-muted": "#71717A",
    "border-iron": "#24242D",
    "border-crimson": "#881337",
    "branch-line": "#52525B",
}
