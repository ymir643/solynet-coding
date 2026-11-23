from textual.theme import Theme

CATHEDRAL_THEME = Theme(
    name="solynet-cathedral",
    primary="#C8A253",      # Gilded Brass (titles, crests, active markers)
    secondary="#9F1239",    # Crimson Wax (focus rings, user sigil, alerts)
    warning="#D99B4E",      # Tarnished Amber (warnings, >=75% context)
    error="#E14D5E",        # Blood Wax (errors, diff removals)
    success="#6BA884",      # Verdigris Patina (passes, diff additions)
    accent="#7AA2B8",       # Cold Steel (paths, symbols, @mentions)
    foreground="#E6DFD3",   # Old Vellum (primary readable prose)
    background="#08080B",   # Blackened Iron (quiet canvas)
    surface="#101016",      # Basalt Slate (composer, startup box, modals)
    panel="#171720",        # Raised Iron (popups, hover states)
    dark=True,
    variables={
        "text-muted": "#8C867E",
        "border-iron": "#272329",
        "border-wax": "#5C1924",
        "branch-line": "#5A555E",
        "block-cursor-foreground": "#08080B",
        "block-cursor-background": "#C8A253",
        "input-selection-background": "#9F12394D",
    },
)

THEME_VARIABLE_DEFAULTS = {
    "text-muted": "#8C867E",
    "border-iron": "#272329",
    "border-wax": "#5C1924",
    "branch-line": "#5A555E",
}
