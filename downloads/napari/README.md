# Rawcam CZI reader for napari

[Download the wheel](rawcam_viewer-0.1.0-py2.py3-none-any.whl). In the Python environment that runs napari, install it with

```sh
python -m pip install "./rawcam_viewer-0.1.0-py2.py3-none-any.whl[napari]"
```

Restart napari and select **Rawcam CZI** when opening a Rawcam recording. Each camera appears as a separate image layer with its own frame count, timestamps, exposure, gain, and recording events.
