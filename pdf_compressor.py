#!/usr/bin/env python3
"""PDF Ghostscript Compressor - A PySide6 desktop app for compressing PDFs."""

import os
import shutil
import sys
import subprocess
import tempfile
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class CompressionWorker(QThread):
    """Worker thread that runs Ghostscript compression without blocking the UI."""

    log = Signal(str)
    progress = Signal(int)
    finished_all = Signal()

    def __init__(self, files: list[Path], level: str):
        super().__init__()
        self.files = files
        self.level = level
        self._cancelled = False
        self._process: subprocess.Popen | None = None

    @staticmethod
    def _cleanup_tmp(path: str):
        try:
            os.unlink(path)
        except OSError:
            pass

    def cancel(self):
        self._cancelled = True
        proc = self._process
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass

    def run(self):
        total = len(self.files)
        for i, pdf in enumerate(self.files):
            if self._cancelled:
                self.log.emit("Cancelled.")
                break

            # Validate input file still exists and is readable
            if not pdf.is_file():
                self.log.emit(f"[{i + 1}/{total}] SKIPPED (missing): {pdf.name}")
                self.progress.emit(int((i + 1) / total * 100))
                continue

            out_dir = pdf.parent / "compressed"
            try:
                out_dir.mkdir(exist_ok=True)
            except OSError as e:
                self.log.emit(f"[{i + 1}/{total}] ERROR creating output dir: {e}")
                self.progress.emit(int((i + 1) / total * 100))
                continue

            out_file = out_dir / pdf.name

            self.log.emit(f"[{i + 1}/{total}] Compressing: {pdf.name}")

            # Ghostscript 10.x SAFER sandbox restricts file read/write to
            # certain paths (e.g. /tmp, /home). To handle files on any mount
            # point, we pipe the input PDF via stdin (-_) and write to a temp
            # file, then move the result to the final destination.
            tmp_fd, tmp_path = tempfile.mkstemp(suffix=".pdf")

            cmd = [
                "gs",
                "-sDEVICE=pdfwrite",
                f"-dPDFSETTINGS=/{self.level}",
                "-dNOPAUSE",
                "-dBATCH",
                "-dQUIET",
                f"-sOutputFile={tmp_path}",
                "-_",  # read PDF from stdin
            ]

            try:
                input_fh = open(pdf, "rb")
            except OSError as e:
                self.log.emit(f"  ERROR opening input: {e}")
                os.close(tmp_fd)
                os.unlink(tmp_path)
                self.progress.emit(int((i + 1) / total * 100))
                continue

            try:
                os.close(tmp_fd)  # Popen will write via gs, not this fd
                self._process = subprocess.Popen(
                    cmd,
                    stdin=input_fh,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                stdout, stderr = self._process.communicate(timeout=300)
                returncode = self._process.returncode
                self._process = None
                input_fh.close()

                if self._cancelled:
                    self.log.emit("Cancelled.")
                    self._cleanup_tmp(tmp_path)
                    break

                if returncode != 0:
                    err_msg = stderr.strip() or stdout.strip() or f"exit code {returncode}"
                    self.log.emit(f"  ERROR: {err_msg}")
                    self._cleanup_tmp(tmp_path)
                else:
                    # Move temp result to final destination
                    shutil.move(tmp_path, str(out_file))
                    orig = pdf.stat().st_size
                    comp = out_file.stat().st_size
                    ratio = (1 - comp / orig) * 100 if orig > 0 else 0
                    self.log.emit(
                        f"  Done: {orig // 1024} KB -> {comp // 1024} KB ({ratio:.1f}% reduction)"
                    )
            except FileNotFoundError:
                self._process = None
                input_fh.close()
                self._cleanup_tmp(tmp_path)
                self.log.emit("  ERROR: Ghostscript (gs) not found. Please install it.")
                break
            except subprocess.TimeoutExpired:
                self._process = None
                input_fh.close()
                self._cleanup_tmp(tmp_path)
                self.log.emit("  ERROR: Timed out after 5 minutes.")
            except OSError as e:
                self._process = None
                input_fh.close()
                self._cleanup_tmp(tmp_path)
                self.log.emit(f"  ERROR: {e}")

            self.progress.emit(int((i + 1) / total * 100))

        self.finished_all.emit()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("PDF Ghost Compressor")
        self.setMinimumSize(600, 450)

        self.pdf_files: list[Path] = []
        self.worker: CompressionWorker | None = None

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        # --- Input buttons ---
        btn_row = QHBoxLayout()
        self.btn_files = QPushButton("Select Files")
        self.btn_folder = QPushButton("Select Folder")
        btn_row.addWidget(self.btn_files)
        btn_row.addWidget(self.btn_folder)
        layout.addLayout(btn_row)

        # --- File count label ---
        self.lbl_status = QLabel("No files selected")
        layout.addWidget(self.lbl_status)

        # --- Compression level ---
        level_row = QHBoxLayout()
        level_row.addWidget(QLabel("Compression level:"))
        self.combo_level = QComboBox()
        self.combo_level.addItems(["screen", "ebook", "printer"])
        self.combo_level.setCurrentIndex(1)  # default: ebook
        level_row.addWidget(self.combo_level)
        level_row.addStretch()
        layout.addLayout(level_row)

        # --- Start / Cancel button ---
        self.btn_start = QPushButton("Start Compression")
        layout.addWidget(self.btn_start)

        # --- Progress bar ---
        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        # --- Log area ---
        self.log_area = QPlainTextEdit()
        self.log_area.setReadOnly(True)
        layout.addWidget(self.log_area)

        # --- Connections ---
        self.btn_files.clicked.connect(self.select_files)
        self.btn_folder.clicked.connect(self.select_folder)
        self.btn_start.clicked.connect(self.toggle_compression)

    def select_files(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "Select PDF Files", "", "PDF Files (*.pdf)"
        )
        if files:
            self.pdf_files = [Path(f) for f in files]
            self.lbl_status.setText(f"{len(self.pdf_files)} file(s) selected")
            self.log_area.appendPlainText(f"Selected {len(self.pdf_files)} file(s).")

    def select_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Folder")
        if folder:
            self.pdf_files = sorted(Path(folder).glob("*.pdf"))
            self.lbl_status.setText(
                f"{len(self.pdf_files)} PDF(s) found in folder"
            )
            self.log_area.appendPlainText(
                f"Folder: {folder} — {len(self.pdf_files)} PDF(s) found."
            )

    def toggle_compression(self):
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            return

        if not self.pdf_files:
            self.log_area.appendPlainText("No files selected.")
            return

        self.progress_bar.setValue(0)
        self.btn_start.setText("Cancel")
        self.btn_files.setEnabled(False)
        self.btn_folder.setEnabled(False)
        self.combo_level.setEnabled(False)

        level = self.combo_level.currentText()
        self.log_area.appendPlainText(f"\n--- Starting compression (level: {level}) ---")

        self.worker = CompressionWorker(self.pdf_files, level)
        self.worker.log.connect(self.log_area.appendPlainText)
        self.worker.progress.connect(self.progress_bar.setValue)
        self.worker.finished_all.connect(self.on_finished)
        self.worker.start()

    def on_finished(self):
        self.btn_start.setText("Start Compression")
        self.btn_files.setEnabled(True)
        self.btn_folder.setEnabled(True)
        self.combo_level.setEnabled(True)
        self.log_area.appendPlainText("--- Finished ---\n")

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            self.worker.wait(3000)
        event.accept()


def main():
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
