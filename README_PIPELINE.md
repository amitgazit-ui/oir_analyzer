# Neural Fluorescence Pipeline

This is an independent Flask application. It does not modify or depend on
`app.py`, `app_v2.py`, or their templates.

## Run

```bash
source .venv/bin/activate
python app_pipeline.py
```

Open `http://127.0.0.1:5055`.

The application lists recordings under `OIR_DATA_ROOTS`. The default is the
current experiment directory, whose name includes a trailing space:

```text
/Users/amitgazit/Desktop/cAMP/02 Experiments/confocal 
```

Use `OIR_DATA_ROOTS` with the platform path separator to allow other roots.
Projects are stored under `instance/oir_pipeline/`. Source OIR files are never
modified or copied.

## Workflow

1. Import an OIR recording or create the deterministic synthetic test movie.
2. Run detection to register frames and propose soma, axon, 5 um axon-segment,
   and synaptic-candidate ROIs.
3. Review candidates in the browser. Low-confidence candidates are hidden until
   `Include uncertain` is enabled.
4. Inspect raw, background-corrected, optional bleach-corrected, and delta-F/F
   traces.
5. Export project JSON, ROI metadata, long-form CSV, wide raw and dF/F CSVs,
   Excel, overlay, and QC. The Excel workbook includes combined trace charts
   and an axon-segment response-versus-distance chart. Trace tables contain
   accepted, visible ROIs only; ROI metadata retains all candidates and review
   states. The axon profile uses paired distance/peak post-stimulation dF/F
   columns and one connected line per axon.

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

Wide trace column names contain the ROI class, displayed label, and database
ROI ID. The `Trace Map` sheet provides the same mapping explicitly. Trace
charts use red palettes for somas, blue palettes for axons/neurites, and orange
palettes for synaptic candidates.

## Tests

```bash
python -m unittest discover -s tests -v
```

The calibration recording split and numerical acceptance targets are stored in
`oir_pipeline/calibration.json`.
