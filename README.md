# OIR Analyzer

A local Flask application for neural fluorescence recordings, ROI review, trace
analysis, and experiment comparison. Supports Olympus OIR/OIB/OIF and TIFF
recordings, with CSV, Excel, image, and JSON exports.

## Getting started

Use Python 3.11 and create a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app_pipeline.py
```

Open <http://127.0.0.1:5055>. On macOS, you can also use
`Launch Pipeline.command` after installing the dependencies.

Set `OIR_DATA_ROOTS` to the directories containing your recordings, separated by
your platform's path separator (`:` on macOS/Linux, `;` on Windows). For example:

```bash
export OIR_DATA_ROOTS="/path/to/recordings"
```

The Olympus import stack uses Bio-Formats through Java; install a compatible
Java runtime if prompted by the reader. Projects and local application data are
stored in `instance/`, which is excluded from Git along with generated outputs.

See [the pipeline guide](README_PIPELINE.md) for workflows, analysis details,
exports, and the experiment dashboard. The older analyzers remain available in
`app.py` and `app_v2.py`.

## Tests

```bash
python -m unittest discover -s tests -v
```
