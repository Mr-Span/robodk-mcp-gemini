"""Settings dialog and persistent station configuration for Antigravity Copilot."""

from __future__ import annotations

from collections import OrderedDict

from PySide6 import QtCore, QtGui, QtWidgets
from robodk import roboapps


class Settings(roboapps.AppSettings):
    """Antigravity Copilot settings persisted in RoboDK station parameters."""

    def __init__(self, settings_param: str = "AntigravityCopilot-Settings"):
        super().__init__(settings_param)
        self._FIELDS_UI = OrderedDict()

        self._FIELDS_UI["SECTION_ACP"] = "$ACP Client & Models$"
        self._FIELDS_UI["acp_command"] = "ACP CLI command"
        self.acp_command = "agy"

        self._FIELDS_UI["acp_args"] = "ACP CLI arguments"
        self.acp_args = "acp"

        self._FIELDS_UI["fast_model"] = "Fast model id"
        self.fast_model = "gemini-4-hydrogen"

        self._FIELDS_UI["deep_model"] = "Deep model id"
        self.deep_model = "gemini-4-neon"

        self._FIELDS_UI["SECTION_WINDOW"] = "$Window & Safety$"
        self._FIELDS_UI["auto_approve_safe_tools"] = (
            "Autonomous auto-review (popup only for critical hardware/security/destructive ops)"
        )
        self.auto_approve_safe_tools = True

        self._FIELDS_UI["experimental_embed_window"] = "Experimental: Embed inside RoboDK"
        self.experimental_embed_window = False

        self._FIELDS_UI["undo_max_mb"] = "Undo auto-pause max station size (MB)"
        self.undo_max_mb = 15

        self._FIELDS_UI["undo_max_ms"] = "Undo auto-pause max save time (ms)"
        self.undo_max_ms = 400

    def get_acp_args_list(self) -> list[str]:
        """Parse ``acp_args`` into an argument vector."""
        import shlex

        raw = str(self.acp_args or "").strip()
        if not raw:
            return ["acp"]
        try:
            parts = shlex.split(raw, posix=True)
            return parts or ["acp"]
        except ValueError:
            return raw.split() or ["acp"]


def runmain() -> None:
    """Entrypoint when invoked directly from RoboDK Tools -> Antigravity Copilot -> Settings."""
    if roboapps.Unchecked():
        roboapps.Exit()
        return

    roboapps.get_qt_app()
    settings = Settings()
    settings.Load()
    settings.ShowUI("Antigravity Copilot Settings")


if __name__ == "__main__":
    runmain()
