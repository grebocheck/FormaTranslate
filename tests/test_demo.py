from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from docx import Document
from lxml import etree
from openpyxl import load_workbook
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QUrl, Slot
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QLineEdit
from ui_support import click, forbid_provider_requests, item

from forma.core.resources import resource_path
from forma.localization import catalog
from forma.presentation import demo, file_dialogs

EXAMPLES = resource_path("ui", "examples")
TERMS = {"source": "Постачальник", "supplier": "Supplier", "vendor": "Vendor"}


def test_example_archives_are_offline_office_files_with_cached_formulas():
    packages = {}
    for variant, label in TERMS.items():
        parts = {}
        with ZipFile(EXAMPLES / f"{variant}.zip") as archive:
            assert archive.namelist() == ["Order-A17.docx", "Order-A17.xlsx"]
            assert archive.testzip() is None
            for name in archive.namelist():
                with ZipFile(BytesIO(archive.read(name))) as office:
                    for member in office.namelist():
                        assert member.endswith((".xml", ".rels"))
                        data = office.read(member)
                        root = etree.fromstring(data)
                        if member.endswith(".rels"):
                            assert all(el.get("TargetMode") != "External" for el in root)
                        if member.startswith("docProps/"):
                            assert len(root) == 0
                        assert not root.xpath('//@*[local-name()="author"]')
                        parts[name, member] = data
            document = Document(BytesIO(archive.read("Order-A17.docx")))
            assert document.tables[0].cell(0, 0).text == label + "\nDelta Tools"
            assert document.tables[1].cell(3, 2).text == "840"
            workbook = archive.read("Order-A17.xlsx")
            sheet = load_workbook(BytesIO(workbook)).active
            assert sheet["A5"].value == label and sheet["A6"].value == "Delta Tools"
            assert [sheet[f"D{i}"].value for i in (11, 12, 13)] == [
                "=B11*C11", "=B12*C12", "=SUM(D11:D12)"
            ]
            cached = load_workbook(BytesIO(workbook), data_only=True).active
            assert [cached[f"D{i}"].value for i in (11, 12, 13)] == [480, 360, 840]
        packages[variant] = parts
    assert packages["vendor"] == {
        key: data.replace(b"Supplier", b"Vendor") for key, data in packages["supplier"].items()
    }


@pytest.mark.parametrize("variant", TERMS)
def test_demo_export_uses_native_save_policy_and_zip_suffix(qapp, tmp_path, monkeypatch, variant):
    attempted = forbid_provider_requests(monkeypatch)

    class WidgetDialog(QFileDialog):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.setOption(QFileDialog.Option.DontUseNativeDialog, True)

    monkeypatch.setattr(file_dialogs, "QFileDialog", WidgetDialog)
    monkeypatch.setattr(demo.QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    notices = []
    backend = SimpleNamespace(
        _pickers=file_dialogs.FilePickers(), _notice=lambda *args: notices.append(args)
    )
    try:
        demo.export_demo(backend, variant)
        dialog = backend._pickers.dialogs[0]
        assert dialog.acceptMode() == QFileDialog.AcceptMode.AcceptSave
        assert dialog.defaultSuffix() == "zip"
        assert not dialog.testOption(QFileDialog.Option.DontConfirmOverwrite)
        dialog.findChild(QLineEdit, "fileNameEdit").setText("example")
        dialog.accept()
        qapp.processEvents()
        assert (tmp_path / "example.zip").read_bytes() == (EXAMPLES / f"{variant}.zip").read_bytes()
        assert notices == [("Приклади збережено у ZIP.", "success")]
        demo.export_demo(backend, variant)
        backend._pickers.dialogs[0].reject()
        assert len(notices) == 1 and not attempted
    finally:
        for dialog in list(backend._pickers.dialogs):
            dialog.reject()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_export_rejects_unsupported_examples_and_never_renames_user_selection(tmp_path):
    notices = []
    paths = []

    def choose(title, callback, **options):
        paths.append(options["directory"])
        callback([str(tmp_path / "unchanged.docx")])
        return SimpleNamespace(setDefaultSuffix=lambda suffix: None)

    backend = SimpleNamespace(
        _pickers=SimpleNamespace(choose=choose), _notice=lambda *args: notices.append(args)
    )
    demo.export_demo(backend, "../other")
    assert not paths
    destination = tmp_path / "unchanged.zip"
    destination.write_bytes(b"keep")
    demo.export_demo(backend, "source")
    assert destination.read_bytes() == b"keep"
    assert not destination.with_suffix(".docx").exists()
    assert len(notices) == 2 and all(kind == "error" for _, kind in notices)


def test_demo_compares_samples_without_settings_queue_or_provider(qapp, monkeypatch):
    attempted = forbid_provider_requests(monkeypatch)
    exports = []

    class ExportOnly(QObject):
        @Slot(str)
        def exportDemo(self, variant):
            exports.append(variant)

    backend = ExportOnly()
    engine = QQmlApplicationEngine()
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(map(str, messages)))
    engine.rootContext().setContextProperty("backend", backend)
    engine.loadData(
        b"""
        import QtQuick
        import QtQuick.Controls
        ApplicationWindow {
            visible: true
            width: 900; height: 560
            property bool wentBack: false
            property string preference: "light"
            Binding { target: Theme; property: "preference"; value: preference }
            DemoPage { anchors.fill: parent; onBackRequested: wentBack = true }
        }
        """,
        QUrl.fromLocalFile(str(resource_path("ui", "DemoFixture.qml"))),
    )
    assert engine.rootObjects(), warnings
    window = engine.rootObjects()[0]
    translator = catalog.CatalogTranslator()
    qapp.installTranslator(translator)
    try:
        title = item(window, "demoDocTitle")
        term = item(window, "demoDocTerm")
        formulas = item(window, "demoFormulaBar")
        assert title.property("text") == "Equipment order" and term.property("text") == "Supplier"
        click(window, "demoSaveTranslationButton")
        click(window, "demoVendorButton")
        assert term.property("text") == "Vendor"
        click(window, "demoFormulasButton")
        assert title.property("text") == "Cost breakdown" and formulas.isVisible()
        assert term.property("text") == "Vendor"
        click(window, "demoOriginalButton")
        assert title.property("text") == "Розрахунок вартості"
        assert term.property("text") == "Постачальник"
        click(window, "demoSaveSourceButton")
        click(window, "demoTranslationButton")
        for i, language in enumerate(catalog.LANGUAGE_METADATA):
            catalog.set_language(language)
            window.setProperty("preference", "dark" if i % 2 else "light")
            engine.retranslate()
            QTest.qWait(20)
            button = item(window, "demoSaveTranslationButton")
            assert button.property("text") == catalog.translate("Зберегти переклади (ZIP)")
            assert button.width() >= button.implicitWidth() - 1
            assert term.property("text") == "Vendor" and formulas.isVisible()
        click(window, "demoSaveTranslationButton")
        click(window, "demoWordButton")
        assert term.property("text") == "Vendor" and not formulas.isVisible()
        click(window, "demoOriginalButton")
        assert title.property("text") == "Замовлення обладнання"
        click(window, "demoSupplierButton")
        assert term.property("text") == "Supplier"
        click(window, "demoExcelButton")
        assert term.property("text") == "Supplier" and formulas.isVisible()
        click(window, "demoBackButton")
        assert window.property("wentBack")
        assert exports == ["supplier", "source", "vendor"]
        assert not attempted
        assert not warnings, warnings
    finally:
        qapp.removeTranslator(translator)
        window.close()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
