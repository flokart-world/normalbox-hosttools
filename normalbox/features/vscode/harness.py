"""Packs the harness into a VSIX file.

The harness is the extension that normalbox installs in the VS Code of
each box. It is plain JavaScript and JSON in
`normalbox/features/vscode/image/harness/`, so packing needs no build
step and no tool of Node.js.
"""

import json
import zipfile
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from xml.etree import ElementTree

from . import LAYER_SOURCE_DIR

SOURCE_DIR = LAYER_SOURCE_DIR / "harness"
VSIX_FILE_NAME = "harness.vsix"
_PACKAGE_FILE_NAME = "package.json"
# A fixed time gives the same bytes for the same inputs, so the build cache
# of Docker keeps the layer until an input changes.
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
_ZIP_FILE_MODE = 0o644

# The defaults of the settings of VS Code that the paste of normalbox needs.
DEFAULT_SETTINGS: Mapping[str, object] = MappingProxyType(
    {
        # When the TUI of Claude Code turns on the kitty keyboard protocol,
        # xterm.js sends Ctrl+Shift+V and Shift+Insert to the TUI as keys, and
        # no paste event occurs (VS Code 1.149.0, Claude Code 2.1.337). With
        # the protocol off, Shift+Enter does not insert a newline, so Alt+Enter
        # takes its place.
        "terminal.integrated.enableKittyKeyboardProtocol": False,
        # In VS Code 1.148.0, a right click with any other value pastes or
        # shows the context menu of the terminal, which has the item Paste.
        # That paste reads the clipboard with navigator.clipboard.readText,
        # which needs a permission that Chrome denies under the switch
        # --deny-permission-prompts.
        "terminal.integrated.rightClickBehavior": "nothing",
    }
)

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


def _add(data: bytes, *, archive: zipfile.ZipFile, name: str) -> None:
    info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
    info.external_attr = _ZIP_FILE_MODE << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, data)


def _read_package() -> dict:
    return json.loads((SOURCE_DIR / _PACKAGE_FILE_NAME).read_bytes())


def extension_id() -> str:
    """Returns the id of the harness, in the form publisher.name."""
    package = _read_package()
    return f"{package['publisher']}.{package['name']}"


def write_vsix(*, directory: Path, settings: Mapping[str, object]) -> None:
    """Writes the VSIX file of the harness into `directory`.

    The defaults of the settings of VS Code in the file are DEFAULT_SETTINGS
    with `settings` over them. `settings` must be JSON values. The file has
    the same bytes for the same sources and the same settings, in any order
    of their keys.
    """
    package = _read_package()
    package["contributes"]["configurationDefaults"] = {**DEFAULT_SETTINGS, **settings}
    package_bytes = (json.dumps(package, indent=2, sort_keys=True) + "\n").encode()
    with zipfile.ZipFile(directory / VSIX_FILE_NAME, "w") as archive:
        _add(_manifest(package), archive=archive, name="extension.vsixmanifest")
        _add(_CONTENT_TYPES.encode(), archive=archive, name="[Content_Types].xml")
        for source in sorted(SOURCE_DIR.iterdir()):
            data = package_bytes if source.name == _PACKAGE_FILE_NAME else source.read_bytes()
            _add(data, archive=archive, name=f"extension/{source.name}")
