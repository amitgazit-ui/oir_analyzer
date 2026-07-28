# Neural Fluorescence Pipeline

This is an independent Flask application. It does not modify or depend on
`app.py`, `app_v2.py`, or their templates.

## Run

```bash
source .venv/bin/activate
pip install python-pptx
python app_pipeline.py
```

Open `http://127.0.0.1:5055`.

The application lists recordings under `OIR_DATA_ROOTS`. By default it reads
recordings from this location:

```text
/Users/amitgazit/Desktop/cAMP/02 Experiments/confocal 
```

The local `confocal ` folder name includes a trailing space. Use
`OIR_DATA_ROOTS` with the platform path separator to override the default roots.
Recordings inside its date subfolders are included.
Projects are stored under `instance/oir_pipeline/`. Source OIR files are never
modified or copied.

## Workflow

1. Import an OIR recording or create the deterministic synthetic test movie.
2. Run detection to register frames and propose soma and axon ROIs.
3. Olympus analysis ROIs embedded in OIR metadata are imported first as
   accepted Soma ROIs, preserving their metadata labels. Olympus stimulation
   regions are imported as accepted Stim ROIs. Regions outside the selected
   image plane are ignored. Automatic detection remains available for axons
   and any additional structures.
4. Draw and accept exactly one Background ROI for subtraction, then accept the
   Soma, Axon, and Stim ROIs that should appear in results. Each signal ROI
   keeps one color across the image overlay, Excel charts, and PNG graphs.
5. Use `Save current ROI layout` for repeated recordings at the same field of
   view. On another recording, choose the saved layout and click
   `Apply layout to this recording`; copied ROIs remain movable and editable.
6. Export a compact ZIP whose file names use the original recording name. Use
   `Save for later analysis` after calculating an activated ROI, then click the
   top `Mean ± SEM` button to export all saved ROIs across projects.

If a cached Zarr chunk becomes unreadable, the trace panel shows
`Repair cached movie`. This rebuilds the local movie cache from the original
recording, recalculates registration, and preserves all ROI annotations.

Suite2p is not installed or executed. The native axon detector uses multiscale
ridge enhancement, activity weighting, skeletonization, and branch filtering.
Each proposed axon is stored as one continuous centerline; its width is only a
measurement band. Likely soma-sized Olympus ellipses are used as exclusion
hints so bright soma edges are not proposed as axons.

Reviewed annotations from the five most recent distinct recordings are used as
transparent calibration data for future detection. The application learns
robust soma/punctum size ranges and conservative per-class proposal limits;
axon length/width priors; and punctum-to-axon distance. Overlapping axon paths
are deduplicated when at least 65% of either path lies within 0.9 um of a
stronger candidate. The source projects and learned values are recorded in
calibration provenance. Proposal limits retain at least two candidates beyond
the largest accepted count seen in the reviewed recordings.

Use the `Existing project` selector to resume a saved review without importing
or detecting again. The prepared blind evaluation project is named
`BLIND EVALUATION - exp010 tuned detector`.

Presentation traces contain accepted, visible Soma, Axon, and Stim ROIs only.
Background ROIs are used for subtraction and are not exported as signal traces.
Wide trace column names contain the ROI class, displayed label, and database
ROI ID. The `Trace Map` sheet provides the same mapping and ROI color
explicitly. Presentation ROIs use a shared high-contrast palette so adjacent
soma, axon, and stimulation traces are easier to distinguish. dF/F is computed
as `(background-subtracted signal - mean baseline) / mean baseline`; the
baseline defaults to frames before the saved stimulus.

## Tests

```bash
python -m unittest discover -s tests -v
```

The calibration recording split and numerical acceptance targets are stored in
`oir_pipeline/calibration.json`.
