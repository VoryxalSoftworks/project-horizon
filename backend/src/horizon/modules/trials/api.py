"""Public interface of the trials module: the sample data of a trial tenant (issue #49).

This is the only file other modules and entrypoints may import (repository-structure §2). `request_sample` is what the
operator's command does; the scheduler then calls `advance_sample` until a forecast is published. A trial's end and
limits (#579) and public sign-up (#580) come later.
"""

from collections.abc import Sequence

from horizon.modules.trials.application.sample import (
    SAMPLE_ITEM,
    SAMPLE_KIND,
    Forecasts,
    RunProgress,
    SampleFiles,
    advance_sample,
    request_sample,
)
from horizon.modules.trials.domain.errors import SampleDataRefused, SampleLoadFailed, TrialsError
from horizon.modules.trials.workflows.files import SampleFilesWorkflow, worker_activities
from horizon.modules.trials.workflows.starter import TemporalSampleFiles

WORKFLOWS: Sequence[type] = (SampleFilesWorkflow,)

__all__ = [
    "SAMPLE_ITEM",
    "SAMPLE_KIND",
    "WORKFLOWS",
    "Forecasts",
    "RunProgress",
    "SampleDataRefused",
    "SampleFiles",
    "SampleLoadFailed",
    "TemporalSampleFiles",
    "TrialsError",
    "advance_sample",
    "request_sample",
    "worker_activities",
]
