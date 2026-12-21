"""Modal dialog windows for SACD Studio."""

from sacd_studio.ui.dialogs.authoring_dsp import AuthoringDspDialog, attach_tooltip
from sacd_studio.ui.dialogs.authoring_settings import AuthoringSettingsDialog
from sacd_studio.ui.dialogs.batch_options import BatchOptionsDialog
from sacd_studio.ui.dialogs.burn_dialog import BurnDiscDialog
from sacd_studio.ui.dialogs.extract_dsp import ExtractDspDialog
from sacd_studio.ui.dialogs.iso_diff_dialog import IsoDiffDialog
from sacd_studio.ui.dialogs.iso_metadata import EditIsoMetadataDialog
from sacd_studio.ui.dialogs.iso_picker import PickIsoTracksDialog
from sacd_studio.ui.dialogs.lookup import OnlineLookupDialog
from sacd_studio.ui.dialogs.tools_settings import ToolsSettingsDialog
from sacd_studio.ui.dialogs.track_editor import EditTrackDialog
from sacd_studio.ui.dialogs.transcode_dsp import TranscodeDspDialog
from sacd_studio.ui.dialogs.transcoder import TranscodeDsdDialog
from sacd_studio.ui.widgets.spectrum_dialog import SpectrumAnalyzerDialog

__all__ = [
    "AuthoringDspDialog",
    "AuthoringSettingsDialog",
    "BatchOptionsDialog",
    "BurnDiscDialog",
    "ExtractDspDialog",
    "IsoDiffDialog",
    "TranscodeDspDialog",
    "attach_tooltip",
    "EditTrackDialog",
    "SpectrumAnalyzerDialog",
    "OnlineLookupDialog",
    "PickIsoTracksDialog",
    "TranscodeDsdDialog",
    "ToolsSettingsDialog",
    "EditIsoMetadataDialog",
]
