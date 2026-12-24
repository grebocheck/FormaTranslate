"""Export the bundled, synthetic Office examples without starting a translation."""

from pathlib import Path

from PySide6.QtCore import QStandardPaths

from forma.core.resources import resource_path
from forma.persistence.files import atomic_bytes

_EXAMPLES = {
    "source": "Order-A17.uk.zip",
    "supplier": "Order-A17.en-supplier.zip",
    "vendor": "Order-A17.en-vendor.zip",
}


def export_demo(backend, variant: str) -> None:
    if variant not in _EXAMPLES:
        backend._notice("Не вдалося зберегти приклади.", "error")
        return

    def save(paths):
        destination = Path(paths[0])
        if destination.suffix.lower() != ".zip":
            # Never change the path after the native overwrite confirmation.
            backend._notice("Вкажіть назву файлу з розширенням .zip.", "error")
            return
        try:
            examples = resource_path("ui", "examples")
            if destination.parent.resolve() == examples.resolve():
                raise OSError("Bundled examples are read-only")
            atomic_bytes(destination, (examples / f"{variant}.zip").read_bytes())
        except (OSError, ValueError):
            backend._notice("Не вдалося зберегти приклади.", "error")
            return
        backend._notice("Приклади збережено у ZIP.", "success")

    downloads = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    dialog = backend._pickers.choose(
        "Зберегти приклади",
        save,
        directory=str(Path(downloads) / _EXAMPLES[variant]),
        name_filter="ZIP (*.zip)",
        save=True,
    )
    dialog.setDefaultSuffix("zip")
