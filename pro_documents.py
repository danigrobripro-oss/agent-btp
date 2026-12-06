"""Extraction sans conservation des fichiers originaux de l'espace Pro."""

from io import BytesIO
from pathlib import Path
import zipfile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from ai_utils import IMAGE_MIMES, MAX_DOC_BYTES, ValidationError, validate_upload

MAX_EXTRACTED_CHARS = 100_000
MAX_PDF_PAGES = 100
MAX_ARCHIVE_ENTRIES = 1_000
MAX_ARCHIVE_EXPANDED_BYTES = 30 * 1024 * 1024

_OOXML_MIMES = {
    ".docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "word/document.xml",
    ),
    ".xlsx": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xl/workbook.xml",
    ),
}


class ProDocumentError(ValidationError):
    """Document non pris en charge ou impossible à extraire en toute sécurité."""


def _checked_mime(data, allowed):
    try:
        return validate_upload(data, allowed, MAX_DOC_BYTES)
    except ValidationError as exc:
        raise ProDocumentError(str(exc)) from exc


def _bounded_text(parts):
    result = []
    length = 0
    for part in parts:
        value = str(part).strip()
        if not value:
            continue
        length += len(value) + 1
        if length > MAX_EXTRACTED_CHARS:
            raise ProDocumentError(
                f"Le texte extrait dépasse la limite de {MAX_EXTRACTED_CHARS} caractères."
            )
        result.append(value)
    return "\n".join(result)


def _validate_ooxml(data, required_part):
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ARCHIVE_ENTRIES:
                raise ProDocumentError("Le document contient trop d'éléments internes.")
            if sum(item.file_size for item in entries) > MAX_ARCHIVE_EXPANDED_BYTES:
                raise ProDocumentError("Le contenu décompressé du document est trop volumineux.")
            names = {item.filename for item in entries}
            if "[Content_Types].xml" not in names or required_part not in names:
                raise ProDocumentError("Le contenu ne correspond pas au format annoncé.")
    except zipfile.BadZipFile as exc:
        raise ProDocumentError("Le document Office est endommagé ou invalide.") from exc


def _extract_pdf(data):
    try:
        reader = PdfReader(BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise ProDocumentError("Les PDF protégés par mot de passe ne sont pas pris en charge.")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ProDocumentError(f"Le PDF dépasse la limite de {MAX_PDF_PAGES} pages.")
        return _bounded_text(page.extract_text() or "" for page in reader.pages)
    except (PdfReadError, ValueError, OSError, EOFError) as exc:
        raise ProDocumentError("Le PDF est illisible ou endommagé.") from exc


def _extract_docx(data):
    try:
        document = Document(BytesIO(data))
    except (PackageNotFoundError, ValueError, zipfile.BadZipFile) as exc:
        raise ProDocumentError("Le document Word est illisible ou endommagé.") from exc
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text for cell in row.cells))
    return _bounded_text(parts)


def _extract_xlsx(data):
    try:
        workbook = load_workbook(
            BytesIO(data),
            read_only=True,
            data_only=True,
            keep_links=False,
        )
    except (InvalidFileException, ValueError, OSError, zipfile.BadZipFile) as exc:
        raise ProDocumentError("Le classeur Excel est illisible ou endommagé.") from exc
    parts = []
    cell_count = 0
    try:
        if len(workbook.worksheets) > 20:
            raise ProDocumentError("Le classeur dépasse la limite de 20 feuilles.")
        for sheet in workbook.worksheets:
            parts.append(f"Feuille : {sheet.title}")
            for row_number, row in enumerate(
                sheet.iter_rows(max_row=2000, max_col=100, values_only=True),
                start=1,
            ):
                cell_count += len(row)
                if cell_count > 200_000:
                    raise ProDocumentError("Le classeur dépasse la limite de cellules analysées.")
                values = [str(value) for value in row if value is not None and str(value).strip()]
                if values:
                    parts.append(f"Ligne {row_number} : " + " | ".join(values))
                if sum(len(part) for part in parts) > MAX_EXTRACTED_CHARS:
                    raise ProDocumentError(
                        f"Le texte extrait dépasse la limite de {MAX_EXTRACTED_CHARS} caractères."
                    )
        return _bounded_text(parts)
    finally:
        workbook.close()


def extract_document(filename, data):
    """Retourne (MIME détecté, texte extrait); les images et PDF scannés renvoient un texte vide."""
    if not data or len(data) > MAX_DOC_BYTES:
        raise ProDocumentError(
            f"Le fichier doit contenir au maximum {MAX_DOC_BYTES // (1024 * 1024)} Mo."
        )
    extension = Path(filename or "").suffix.lower()
    if extension == ".pdf":
        mime_type = _checked_mime(data, {"application/pdf"})
        return mime_type, _extract_pdf(data)
    if extension in _OOXML_MIMES:
        mime_type, required_part = _OOXML_MIMES[extension]
        if not data.startswith(b"PK\x03\x04"):
            raise ProDocumentError("Le contenu ne correspond pas au format Office annoncé.")
        _validate_ooxml(data, required_part)
        if extension == ".docx":
            return mime_type, _extract_docx(data)
        return mime_type, _extract_xlsx(data)
    if extension in {".jpg", ".jpeg", ".png", ".webp"}:
        return _checked_mime(data, IMAGE_MIMES), ""
    if extension == ".txt":
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ProDocumentError("Le fichier texte doit être encodé en UTF-8.") from exc
        return "text/plain", _bounded_text([text])
    raise ProDocumentError("Formats pris en charge : PDF, DOCX, XLSX, TXT, JPEG, PNG et WEBP.")
