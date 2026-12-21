"""Workspace tab views and controller mixins for SACD Studio."""

from sacd_studio.ui.tabs.batch_tab import BatchTabMixin
from sacd_studio.ui.tabs.burn_tab import BurnTabMixin
from sacd_studio.ui.tabs.create_tab import CreateTabMixin
from sacd_studio.ui.tabs.extract_tab import ExtractTabMixin
from sacd_studio.ui.tabs.inspect_tab import InspectTabMixin
from sacd_studio.ui.tabs.library_tab import LibraryTabMixin
from sacd_studio.ui.tabs.transcode_tab import TranscodeTabMixin

__all__ = [
    "CreateTabMixin",
    "ExtractTabMixin",
    "InspectTabMixin",
    "BatchTabMixin",
    "TranscodeTabMixin",
    "BurnTabMixin",
    "LibraryTabMixin",
]
