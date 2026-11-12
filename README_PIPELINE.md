# Neural Fluorescence Pipeline

This is an independent Flask application. It does not modify or depend on
`app.py`, `app_v2.py`, or their templates.

## Run

```bash
.venv_local/bin/python app_pipeline.py
```

Open `http://127.0.0.1:5055`.

The repaired local environment is `.venv_local`; the launcher prefers it when
available and otherwise uses `.venv`. If startup stalls, check whether macOS has
offloaded the project or its environment to cloud storage and keep these files
downloaded locally.

Alternatively, double-click `Launch Pipeline.command` to start the server and
open the browser. Keep its Terminal window open while using the application.

The application lists recordings under `OIR_DATA_ROOTS`. The default is the
current experiment directory, whose name includes a trailing space:

```text
/Users/amitgazit/Desktop/cAMP/02 Experiments/confocal 
```

The USB drive `/Volumes/NO NAME` is also searched automatically, including all
its subfolders (such as `gcamp`). Connect the drive before refreshing the file
list. Supported recordings are OIR, OIB, OIF, TIF, and TIFF; other file types
are not shown in the recording selector.

Use `OIR_DATA_ROOTS` with the platform path separator to override these roots.
Projects are stored under `instance/oir_pipeline/`. Source OIR files are never
modified or copied.

## Workflow

1. Import an OIR recording or create the deterministic synthetic test movie.
   Select Channel 1, Channel 2, or Both channels. Both imports up to two available
   channels as separate, labelled projects; a single-channel recording creates one
   project. Use Existing project to switch channels. Each has independent ROIs,
   background correction, detection, traces, and exports. Review and analyze each
   channel project separately; the channels are not averaged together.
2. Run detection to register frames and propose soma, axon, 5 um axon-segment,
   and synaptic-candidate ROIs.
3. Review candidates in the browser. Low-confidence candidates are hidden until
   `Include uncertain` is enabled.
4. Inspect raw, background-corrected, optional bleach-corrected, and delta-F/F
   traces.
5. Export project JSON, ROI metadata, long-form CSV, wide raw and dF/F CSVs,
   Excel, overlay, and QC. The Excel workbook includes combined trace charts
   and an axon-segment response-versus-distance chart.

Suite2p is not installed or executed. The native axon detector uses multiscale
ridge enhancement, activity weighting, skeletonization, and branch filtering.

## Tests

```bash
python -m unittest discover -s tests -v
```

The calibration recording split and numerical acceptance targets are stored in
`oir_pipeline/calibration.json`.

## Experiment comparison dashboard

Open **Experiment dashboard** in the analysis header (or `/dashboard`). Select
accepted, visible signal ROIs from multiple projects. Choose recording-start or
first-stimulation alignment and specify baseline and response windows in aligned
seconds. Stimulation alignment requires an event in every selected project.

The dashboard subtracts the manual background ROI and calculates
`ΔF/F = (F - F₀) / F₀`, where F₀ is the mean corrected fluorescence in the
baseline window (start inclusive, end exclusive). It displays F₀, baseline frame
count and baseline mean ΔF/F for every ROI. Nonpositive F₀ and non-finite traces
are rejected. The main pipeline also now marks ΔF/F undefined for nonpositive
F₀, invalidates old trace caches, and excludes stimulation onset from its default
pre-stimulation baseline. Existing exports on disk are not rewritten.

ROIs are averaged within each recording. Choose equal recording weights, or
recordings within well and wells within culture with equal culture weights. Curves are linearly interpolated over the shared time range using the
coarsest median sampling interval; there is no extrapolation. SD uses n−1 and
SEM is SD/√n, with both undefined for n=1. Recordings are not necessarily
independent biological replicates. Peak, peak time, mean and trapezoidal AUC are
reported per recording over the sampled response window. These are descriptive
statistics, not hypothesis tests.

Download PNG for PowerPoint, SVG for vector editing, CSV for aligned curves,
or JSON for the full numerical results, normalization audit and selected
settings. Controls apply when **Compare selected experiments** is pressed;
exports reuse that numerical snapshot. Save a named analysis to retain the
snapshot and ROI selection after restarting. Culture/well grouping is supported
when those identifiers are supplied. A single ZIP can contain all saved groups.


### Import older CSV experiments

Open **Import an old CSV — no OIR needed** on the dashboard, choose a CSV,
review the first rows, and map signal columns. The importer recognizes common
ImageJ `Mean1`/`Mean2` and `df/f` columns and pipeline `time_s` columns. Select
raw fluorescence, corrected fluorescence, ΔF/F fraction, or ΔF/F percent.
For raw fluorescence, choose a background column or explicitly select no
background subtraction. For long-form tables, select one signal column and an
ROI ID column. Each file represents one experiment; all its ROIs must share
increasing timestamps. Rows must be time points, not a list of static ROI
measurements. Select individual traces or an existing average, not both.

Time units can be seconds, milliseconds, minutes, or frame numbers. Without
a time column, enter the sampling interval in seconds (time starts at zero).
Frame numbers also require an interval. Optional stimulation time is entered
in seconds in the converted time coordinates. Missing/non-finite signal values
and repeated timestamps are rejected with an explicit error.

Saved imports live in `instance/oir_pipeline/csv_imports/` as normalized JSON
with source filename and mapping settings. They survive restarting the app and
can be compared and exported without reading any OIR file. Original CSV files
are unchanged. Exact repeat imports with identical settings reuse the same ID.
Import additional experiments one at a time, then select them together.

Imported ΔF/F is preserved (percent is divided by 100), not normalized again.
Its original F₀ is unavailable and is labeled accordingly. Fluorescence imports
use the dashboard baseline to recalculate ΔF/F. An imported average remains one
trace; it cannot reconstruct individual ROI variation or biological replicates.

### Import Excel (.xlsx)

The same import panel accepts `.xlsx` directly. Choose a worksheet, set its
header row (default 1), and preview the columns. Legacy `Time (s)`,
`Soma ΔF/F₀`, `Axon ΔF/F₀`, and corrected-fluorescence headers are recognized.
Select a trace-data sheet rather than a summary or chart-only sheet. Each saved
sheet import is one experiment in the comparison; do not count multiple sheets
from the same recording as independent replicates. Existing CSV import continues
to work.

Excel formulas are read using values saved in the workbook, never executed.
If a selected formula cell has no saved value, recalculate and save in Excel,
then import again. Original workbooks are unchanged. Imported data and worksheet
mapping persist locally, so subsequent comparisons require neither Excel nor OIR.

## Explicit timing and normalization (October 2026 correction)

New acquisition imports use OME Plane DeltaT units and TheT ordering. Incomplete
metadata requires an explicitly verified interval (seconds/frame) and its source.
The import form exposes those fallback fields; they clear after import. Existing
projects without timing provenance must be verified in the trace panel before
analysis. Saving an interval preserves the preceding timing in `timing_history`.

Stimulation is a separate experiment-specific list. The UI accepts one line per
event: `start_s, duration_ms, response_window_s`; blank means no recorded events.
The events API also accepts `frame_number` with `frame_indexing` equal to
`zero-based` or `one-based`. It converts once using current timestamps and retains
that input provenance. Later interval edits leave event seconds unchanged and
update the first frame at/after the event. Unverified historical `OIR stimulation`
configuration rows are excluded from active events. Synchronized-acquisition
metadata is preserved for review, never promoted automatically to external puffs.

Select a baseline explicitly in seconds: start inclusive, end exclusive. The
selected baseline persists only within that experiment, including export. The UI
shows zero-based frame bounds, sample count, actual sample times, F0, and warnings.
Fewer than ten samples is a short-baseline warning; one sample cannot establish
background variability. Post-stimulus baselines are flagged and normalization is
unavailable. Missing events or response windows disable the corresponding metrics.

Only the selected manual background is subtracted. Local/global estimates remain
diagnostic traces. Raw, selected background, corrected, and normalized signals
remain separate. A nonpositive/nonfinite F0, missing measurements, corrected
samples at/below zero, or F0 within three baseline-background temporal SDs makes
normalization unavailable. This SD includes drift and is a conservative screen,
not a calibrated estimate of camera noise or ROI-selection bias. No epsilon,
absolute denominator, clipping, offset, detrending, or bleaching correction rescues
an invalid trace. Background-driven apparent increases with nonincreasing raw
signal suppress associated event metrics. Review placement using the movie frame
slider and background overlay; an acceptable denominator does not certify the ROI.

Kinetics use recorded events and explicitly bounded response windows. Onset is the
first sampled value above baseline dff mean + 3 SD (a threshold crossing, not a
causal inference). Peaks use unmodified dff by default. Subsequent fluctuations
are not additional events. Legacy frame-protocol helpers remain only for explicit
compatibility callers; the application and exports never invoke them to generate
cycles. Obsolete app.py/app_v2.py measurement entry points are disabled; launch
app_pipeline.py. Regression deliverables and the cause audit are under
`outputs/fluorescence_regression/`. Reproduce the workbook input using
`scripts/regression_fluorescence.py` in the project environment.

## Group review, three graphs, and saved analyses

The dashboard supports PACmn activation, sensor-only light controls, and local
neuromodulator application. Use **Labels** on a recording, or select ROIs from
several recordings and **Label recordings together**. Enter experiment type,
condition (including compound/concentration), sensor/channel and protocol.
Culture, well and field of view are optional for older recordings. Blank bulk
fields leave existing identifiers unchanged. Labels persist in the local database.

Choose an experiment group and one ROI structure. Check exactly the ROIs to
include; per-recording and filtered select-all/clear actions are available.
Selections persist in this browser. The dashboard rejects mixed experiment
types, conditions, sensors, protocols, and ROI structures when comparing.
Nonresponders are not automatically excluded.

PACmn groups default to separate event-aligned cycles. Every selected recording
must have the same number of reviewed events; no activation is inferred from a
response or a microscope configuration. Response windows must end before the
next activation. All cycles retain the same explicitly selected baseline before
activation 1, preserving cumulative changes. Optional cycle averaging averages
cycles within each ROI before recording/well/culture averaging. Cycles and ROIs
never increase the replicate count. Imported dF/F retains its original baseline.

Each result has three views: mean ± SEM, mean only, and all selected individual
ROIs coloured by recording. Separate cycles appear in separate rows. Choose
culture averaging to average ROIs within recording, recordings within well, then
wells within culture with equal culture weights. All selected recordings need
culture and well IDs for this mode. Recording averaging is available explicitly
for older data; its SEM is not a biological-replicate SEM. n=1 has no SEM.
The calculation audit and JSON retain the exact settings and selected ROIs.

**Save/update displayed analysis** gives the comparison a name. Saved analyses
contain both the selected ROI IDs/settings and the numerical result. They live
in SQLite under `instance/oir_pipeline`, survive restarting, and do not require
individual recording exports. To extend one later:

1. Open the named analysis.
2. Import additional recordings if needed, label them with the matching group,
   and select their approved ROIs alongside the existing selection.
3. Press Compare, then Save/update displayed analysis.
4. Download this group as one ZIP, or download all saved groups in one ZIP.

A ZIP contains one folder per group with the three PNG graph views, one CSV
including individual selected ROIs and summary curves, and JSON with settings,
normalization audit and provenance. Saved results are snapshots, never silently
remeasured on download. A comparison reuses each ROI measurement across cycles;
previews/exports reuse the same result. Unsaved snapshots are held in memory
(up to eight), while named analyses persist on disk. Keep the application and
its `instance/oir_pipeline` folder to retain saved work. Graph and data downloads
remain available individually if desired.

The movie review shows acquisition interval/rate, observed duration, channel,
timing source, irregular intervals, and an event table with seconds plus both
frame index conventions. Saved Olympus stimulation configuration is shown
separately as unverified. Copying a candidate requires an explicit frame-number
convention; it still requires checking and saving in the event editor.

Detection now proposes up to three background regions using cached mean and
variation images, avoiding detected signal regions and zero-valued borders.
Suggestions are pending, not accepted or subtracted. Review movie frames and
approve exactly one background. **Suggest background** also works on existing
projects without an active background; existing backgrounds are preserved.
These candidates are heuristics, not calibrated confidence estimates. Crowded
images may require a manually drawn background. Soma/axon detection remains an
editable suggestion workflow.

Folder import queues, acquisition-specific speed benchmarks, and automatic
background-trace previews are not implemented by this update. Source movie
import/registration still has its existing cost; reusing cached projects avoids
re-importing them.
