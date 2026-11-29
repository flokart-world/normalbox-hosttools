"""Packs the harness into a VSIX file.

The harness is the extension that normalbox installs in the editor of each
box. It is plain JavaScript and JSON in `image/harness/`, so packing
needs no build step and no tool of Node.js.
"""

import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from . import HOSTTOOLS_ROOT

SOURCE_DIR = HOSTTOOLS_ROOT / "image" / "harness"
VSIX_FILE_NAME = "harness.vsix"
# A fixed time gives the same bytes for the same sources, so the build cache
# of Docker keeps the layer until a source changes.
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
_ZIP_FILE_MODE = 0o644

_VSIX_NAMESPACE = "http://schemas.microsoft.com/developer/vsx-schema/2011"
_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension=".json" ContentType="application/json"/>'
    '<Default Extension=".js" ContentType="application/javascript"/>'
    '<Default Extension=".vsixmanifest" ContentType="text/xml"/>'
    "</Types>\n"
)


def _manifest(package: dict) -> bytes:
    root = ElementTree.Element("PackageManifest", {"Version": "2.0.0", "xmlns": _VSIX_NAMESPACE})
    metadata = ElementTree.SubElement(root, "Metadata")
    ElementTree.SubElement(
        metadata,
        "Identity",
        {
            "Language": "en-US",
            "Id": package["name"],
            "Version": package["version"],
            "Publisher": package["publisher"],
        },
    )
    ElementTree.SubElement(metadata, "DisplayName").text = package["displayName"]
    ElementTree.SubElement(metadata, "Description").text = package["description"]
    installation = ElementTree.SubElement(root, "Installation")
    ElementTree.SubElement(
        installation, "InstallationTarget", {"Id": "Microsoft.VisualStudio.Code"}
    )
    ElementTree.SubElement(root, "Dependencies")
    assets = ElementTree.SubElement(root, "Assets")
    ElementTree.SubElement(
        assets,
        "Asset",
        {
            "Type": "Microsoft.VisualStudio.Code.Manifest",
            "Path": "extension/package.json",
            "Addressable": "true",
        },
    )
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)


def _add(archive: zipfile.ZipFile, name: str, data: bytes) -> None:
    info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
    info.external_attr = _ZIP_FILE_MODE << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, data)


def _read_package() -> dict:
    return json.loads((SOURCE_DIR / "package.json").read_bytes())


def extension_id() -> str:
    """Returns the id of the harness, in the form publisher.name."""
    package = _read_package()
    return f"{package['publisher']}.{package['name']}"


def write_vsix(directory: Path) -> None:
    """Writes the VSIX file of the harness into `directory`.

    The file has the same bytes for the same sources.
    """
    package = _read_package()
    with zipfile.ZipFile(directory / VSIX_FILE_NAME, "w") as archive:
        _add(archive, "extension.vsixmanifest", _manifest(package))
        _add(archive, "[Content_Types].xml", _CONTENT_TYPES.encode())
        for source in sorted(SOURCE_DIR.iterdir()):
            _add(archive, f"extension/{source.name}", source.read_bytes())
